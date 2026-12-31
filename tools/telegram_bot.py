"""Private-chat Bot API polling, request deduplication and verified reply delivery."""

import base64
import hashlib
import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext, suppress
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import httpx
from pydantic import TypeAdapter
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.browser_access import SitePermissionsBusy
from core.control import Access, Control, membership_access, private_file
from core.controller_config import Config
from core.documents import (
    Document,
    document,
    is_document,
    is_string_list,
    load_document,
    string_field,
)
from core.editorial_choices import (
    available_batches,
    batch_view,
    choose,
    format_board,
    format_pick_receipt,
    plans,
    reference_filter,
    refresh_receipt,
    signature,
)
from core.emergency import (
    EmergencyStop,
    action_window,
    check_running,
    epoch,
    private_state_dir,
)
from core.locks import ResourceBusy, locked
from core.model_manager import WaitingMaster
from core.production_health import heartbeat
from core.project_budget import ProjectLimitReached
from core.project_management import edit_project
from core.project_models import ProjectDataDenied, ProjectModels
from core.project_overview import project_overview
from core.project_permissions import SiteCapacity, project_permissions
from core.project_products import ProductConflict
from core.project_schedules import ScheduleConflict, human_control
from core.project_skills import MAX_PACKAGE, Package, SkillError, global_names
from core.project_workers import ProjectWorkers
from core.studio import (
    MAX_UPLOAD,
    PROGRESS_INTERVAL,
    WAIT_INTERVAL,
    WAITING,
    Desk,
    StudioError,
    failed_look,
    look_numbers,
    receipt,
    safe_retry,
)
from core.supervisor import binding_for
from core.team_policy import (
    DEFAULT_TASK_DATA_CLASS,
    DataClass,
    Management,
    Mode,
    Role,
    TeamRequest,
    digest,
)
from tools import telegram_dialogue as dialogue
from tools.backup_alerts import pending_alerts
from tools.local_tasks import Arguments, execute
from tools.skill_sources import download, github_package
from tools.telegram_ingress import TelegramRoutes, receive_update
from tools.telegram_permissions import manage_permissions
from tools.telegram_reply import build_reply
from tools.telegram_schedules import schedule_command, topic_command
from tools.telegram_supervisor import HELP as SUPERVISOR_HELP
from tools.telegram_supervisor import Supervisor
from tools.telegram_text import (
    drive_problem,
    intervention,
    page_text,
    project_question,
    raw_request,
    readable,
)
from workflows.plans import ResultVerificationError
from workflows.verification import RecoveryError, VerifierError

_DENIED = "请求未获受理，请核对权限、项目和当前状态。发送 /help 查看用法。"
_ADMIN_COMMANDS = ("/new", "/members", "/assign", "/unassign", "/stopall", "/permissions", "/purpose", "/manage")
_APPROVAL_PAGE_BYTES = 8 * 1024 * 1024
_PENDING_REPLY: Document = {"$or": [
    {"status": "PREPARED", "send_after": {"$exists": True}},
    {"status": {"$in": ["INSTALL_QUEUED", "INSTALL_APPLYING", "MANAGE_QUEUED", "MANAGE_APPLYING", *dialogue.PENDING]}},
]}
_CHAT_ORDER_INDEX = "pending_chat_order_v3"


def _compact_json(value: object, *, sort_keys: bool = False) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"), sort_keys=sort_keys)


def _approval_page(ctl: Control, project: str, after: str | None) -> tuple[list[Document], str | None]:
    items: list[Document] = []
    last_cursor = None
    # Reserve room for the JSON wrapper, array delimiters and the continuation command.
    used = 1024
    with closing(ctl.pending_entries(project, after)) as entries:
        for item, cursor in entries:
            if len(items) == 20:
                return items, last_cursor
            size = len(_compact_json(item).encode()) + 1
            if items and used + size > _APPROVAL_PAGE_BYTES:
                return items, last_cursor
            used += size
            items.append(item)
            last_cursor = cursor
    return items, None


def _assignment(cmd: str, args: str) -> tuple[str, str] | None:
    if cmd in ("/assign", "/unassign"):
        parts = args.split()
        if len(parts) == 2:
            return parts[0], parts[1]
    return None


def _reply_project(cmd: str, args: str, selected: str, assignment: tuple[str, str] | None) -> str:
    if cmd in ("/new", "/use"):
        return args
    if cmd == "/members":
        return args or selected
    if cmd in ("/assign", "/unassign"):
        return assignment[0] if assignment else ""
    if cmd in ("/help", "/start", "/projects", "/skills", "/stopall"):
        return ""
    return selected


def _manual_result(control: Control, project: str, run: str, chat: int) -> object:
    try:
        return control.task(project, run, "result", telegram_chat=chat)
    except (RecoveryError, ResultVerificationError, VerifierError, OSError):
        _ = control.config(project)
        return f"成果未通过核验。请核对执行证据后重新获取结果。\n任务 {run}"


_SHOOT_VALIDITY = "开拍卡片不设时限。请在原项目使用，分镜或费用变更后需重新确认。"


def _video_shoot(ctl: Control, project: str, intent: dialogue.Intent) -> str | None:
    if intent.action != "studio":
        return None
    match = re.fullmatch(r"(render|library produce) ([a-f0-9]{16})", intent.args.strip())
    if not match:
        return None
    operation, key = match.groups()
    target = Desk(ctl, project).find(key)
    if operation == "library produce":
        return key if target["action"] == "library" and target.get("shot_briefs") else None
    if dialogue.image_plan(target) and not target.get("preparation_for"):
        return None
    return key if target.get("plan_hash") else None


def _offer_valid(offer: Document, shoot: str | None) -> bool:
    # Preserve the deadline printed on previously issued cards.
    if "expires" in offer:
        return float(str(offer["expires"])) > time.time()
    return bool(shoot and offer.get("shoot") == shoot)


def _confirmation(
    reply: Document,
    intent: dialogue.Intent,
    question: str,
    seal: str,
    label: str = "确认执行",
    *,
    shoot: str | None = None,
) -> Document:
    token = os.urandom(12).hex()
    reply["reply_markup"] = {
        "inline_keyboard": [
            [
                {"text": text, "callback_data": f"talk/{token}/{code}"}
                for text, code in ((label, "ok"), ("修改", "edit"), ("取消", "cancel"))
            ]
        ]
    }
    return {
        "intent": intent.model_dump(),
        "seal": seal,
        "summary": question,
        **({"shoot": shoot, "issued": time.time()} if shoot else {"expires": time.time() + 900}),
        "token": token,
    }


def _command_reply(address: Document, cmd: str, result: object, *, raw: bool = False,
                   as_document: bool = False, page: int = 1, run: str = "") -> Document:
    if isinstance(result, str) and not raw:
        body = result
    elif not raw:
        body = readable(cmd, result)
    elif cmd in ("/approval", "/approvals"):
        body = _compact_json(result)
        if len(body) <= 3500:
            pretty = json.dumps(result, ensure_ascii=False, default=str, indent=2)
            if len(pretty) <= 3500:
                body = pretty
    else:
        body = json.dumps(result, ensure_ascii=False, default=str, indent=2)
    if cmd == "/screenshot" and isinstance(result, str):
        return {**address, "method": "sendPhoto", "photo": result}
    if not raw and (cmd == "/project" or (cmd == "/result" and run)):
        body = page_text(body, page, "/result " + run if cmd == "/result" else cmd)
    if as_document or len(body.encode("utf-16-le")) > 7000:
        caption = cmd if raw else body[:360] + "\n… 完整内容见纯文本附件。"
        if cmd in ("/approval", "/approvals") and is_document(result) and isinstance(result.get("next"), str):
            caption += "\n下一页：" + string_field(result, "next")
        return {
            **address,
            "method": "sendDocument",
            "caption": caption,
            "document": {
                "filename": "permissions.txt"
                if cmd == "/permissions"
                else ("details.json" if raw else "details.txt"),
                "content": body,
            },
        }
    return {**address, "method": "sendMessage", "text": body}


def _referenced_reply(control: Control, project: str, chat: int, address: Document, ref: Document) -> Document:
    run = string_field(ref, "run")
    try:
        result = _manual_result(control, project, run, chat)
    except (ValueError, KeyError):
        # A missing run also requires a fresh request. Never reuse old bytes.
        _ = control.config(project)
    else:
        if is_document(result) and _matches_result(ref, result):
            return _command_reply(address, "/result", result, raw=ref.get("raw", True) is True,
                                  as_document="raw" not in ref, page=int(str(ref.get("page", 1))), run=run)
    return _command_reply(address, "/result", f"原成果内容已变更或未通过核验。请重新发送 /result {run} 获取可核验的结果。")


def _result_evidence(report: Document) -> str:
    # The Drive worker can update its delivery receipt after the task finishes.
    # Everything else (including nested worker output and declared artifacts) stays bound.
    evidence = {key: value for key, value in report.items() if key != "google_drive"}
    return hashlib.sha256(_compact_json(evidence, sort_keys=True).encode()).hexdigest()


def _matches_result(ref: Document, report: Document) -> bool:
    if "evidence_sha256" in ref:
        return _result_evidence(report) == ref["evidence_sha256"]

    # Older receipts hashed the formatted attachment, including Drive state. The
    # initial pending state is reconstructible; never infer equality without its hash.
    def old_hash(snapshot: Document) -> str:
        body = json.dumps(snapshot, ensure_ascii=False, default=str, indent=2)
        return hashlib.sha256(body.encode()).hexdigest()

    expected = ref.get("sha256")
    if not isinstance(expected, str):
        return False
    return old_hash(report) == expected or (
        "google_drive" in report and old_hash({**report, "google_drive": {"state": "pending"}}) == expected
    )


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
        "用 /project 或直接问「这个项目做什么、有哪些 Worker 和定时任务？」查看项目现况。/project 2 查看下一页。",
        "默认直接回复正文。要看原始数据，发送 /json /project 或 /json /result <任务ID>。",
        "已登记的项目交付品可直接说「写一篇短帖」。其他项目成品用 /deliver files <要求> 或 /deliver report <独立报告要求>。日常问答直接回复。",
        "",
        "选择团队和工具",
        "可以直接讨论、追问或回复一条旧消息继续。发送「新话题」或 /chat_reset 切换上下文。计费制作和共享修改请核对按钮。",
        "/studio 查看当前项目制作台的操作说明、分镜和制作队列。",
        "/skills 查看全局技能，有当前项目时也列出项目技能。/skill_install <GitHub 地址> 安装，或发送 SKILL.md、ZIP 附件并填写说明 /skill_install。/skill_remove <名称> 卸载。",
        "/agents 查看 Worker 和角色，/agent <Worker> [角色] 指定执行者。",
        "/mode <模式> 选择 single、pipeline、parallel、debate、review_repair 或 study。偏好仅在当前项目生效，/mode auto 恢复按任务决定。",
        "/resource 查看浏览器和桌面资源，/resource <资源> 选择，/resource auto 恢复自动选择。",
        "",
        f"/task <public|internal|restricted> <说明> 为这一次任务声明资料等级。普通文本默认 {DEFAULT_TASK_DATA_CLASS}。",
        "/schedules 列出我的定时任务。/schedule daily 名称 HH:MM 时区 任务说明 创建每日计划；/schedule weekly 名称 2,5 HH:MM 时区 任务说明 创建每周计划。",
        "/schedule show|pause|resume|delete 名称 查看、暂停、恢复或删除。",
        "/pitches 查看各系列本周选题。/pitches <计划名> 查看该系列的候选，复制 /pick <本期标识> <编号> 选一篇开写。",
        "都不满意时点「都不满意，换一批」或发 /pitches refresh <本期标识>，本期旧题仍可选。",
        "/pitches <计划名> <批次> 查看旧题。自动重试用完会收到通知，可发 /pitches retry <计划名>。",
        "/topics 查看当前项目的共享长文主题。项目成员可发 /topic <计划名> 后直接描述主题，或用 /topic clear <计划名> 清空。",
        "跟进任务",
        "/tasks 列出任务，/status 查看项目状态，/status <任务ID> 查看单个任务。",
        "/logs <任务ID> 查看日志，/result <任务ID> 获取结果。",
        "/pause <任务ID> 暂停，/resume <任务ID> 恢复，/stop <任务ID> 停止。",
        "/retry_post <任务ID> <编号> 只重试该批次中指定的退稿。",
        "/sessions 列出会话，/desktop 查看接管方式，/screenshot [桌面资源] 获取截图。",
        "",
        "审批和发布",
        "首次访问新网站时，Worker 会申请项目授权。普通用户可以审批自己任务的网站申请。",
        "/approvals 列出待办，可按回复中的命令翻页。/approval <引用> 查看详情，核对后用 /approve <引用> 或 /reject <引用>。",
        "/accounts 查看账号，/account_status <账号ID> 查看状态，/drafts 查看草稿，/publications 查看发布记录。",
    ]
    if ctl.actor.principal == f"telegram-{chat}":
        lines.extend(["", "/fix <修复描述> 提交代码修复任务。"])
    if ctl.actor.admin:
        lines.extend(
            [
                "",
                "管理员命令",
                "/manage worker <实例> <调整要求> 或 /manage schedule <共享计划名> <调整要求>，由主控修改当前项目的配置。",
                "/schedules shared 查看共享计划，/schedule shared show <名称> 查看详情。",
                "/purpose <公开用途说明> 设置当前项目简介，对项目成员和规划模型可见。",
                "/new <名称> 创建项目，/members <项目> 查看可分配的用户。",
                "/assign <项目> <用户ID> 分配项目，/unassign <项目> <用户ID> 收回项目。",
                "/permissions 查看项目允许的网站和桌面应用。",
                "查看后用 /permissions allow <资源> <值> 授权，或用 /permissions deny <资源> <值> 收回权限。",
                "/stopall 紧急停止所有任务。",
            ]
        )
    lines.extend(["", "随时发送 /help 可以再次查看。"])
    return "\n".join(lines)


def _pitch_message(board: Document, chat: int) -> Document:
    reply: Document = {"method": "sendMessage", "chat_id": chat, "text": format_board(board, notification=True)}
    buttons: list[list[dict[str, str]]] = []
    batches = available_batches(board)
    if board["state"] == "ready":
        ref = board["reference"]
        choices = TypeAdapter(list[Document]).validate_python(board["choices"])
        buttons.append([{"text": f"选 {i}", "callback_data": f"pick/{ref}/{i}"} for i in range(1, len(choices) + 1)])
        if "series" in board and not board.get("archived"):
            buttons.append([{"text": "都不满意，换一批", "callback_data": f"pick/{ref}/refresh"}])
    number = int(str(board.get("batch_number", len(batches) if board["state"] == "ready" else len(batches) + 1)))
    links = [{"text": f"查看第 {i} 批", "callback_data": f"pick/{batches[i-1]['reference']}/view"}
             for i in (number - 1, number + 1) if 1 <= i <= len(batches)]
    if links:
        buttons.append(links)
    if buttons:
        reply["reply_markup"] = {"inline_keyboard": buttons}
    return reply


def _creative_plan(row: Document) -> str:
    action = string_field(row, "action")
    args = str(row.get("args", ""))
    fix = row.get("suggested_fix")
    if (row.get("state") != "failed" or not args.strip() or row.get("epoch") != epoch()
            or any(row.get(k) for k in ("group", "internal_plan", "retry_stage", "stop", "withdrawn", "look_next",
                                        "look_from", "preparation_for", "production", "repair_of", "group_id",
                                        "master", "sequence_id", "board_pending", "resume_id"))
            or args.casefold().split()[0] in ("retake", "pick", "images", "edit", "resume-images", "series")):
        return ""
    if not row.get("creative_decision"):
        if action in ("plan", "reference", "first", "remix") or (
                action == "library" and args.startswith(("serial story ", "serial plan ", "sequence "))):
            return f"{action} {args}"
        return ""
    if not isinstance(fix, str) or not fix.strip() or len(args) + len(fix) > 3950:
        return ""
    if action == "library":
        if not args.startswith(("serial story ", "serial plan ", "sequence ")):
            return ""
        if args.startswith("serial story ") and len(args.partition(" story ")[2]) + len(fix) > 1980:
            return ""
    elif action not in ("plan", "reference", "first", "remix"):
        return ""
    return f"{action} {args}。按创意预审建议修改：{fix}"


class BotRateLimited(ValueError):
    def __init__(self, delay: int):
        super().__init__("Bot API rate limit")
        self.delay: int = delay


class BotRefused(ValueError):
    """Telegram explicitly confirmed this message was not accepted."""


class PollUnavailable(ValueError):
    """Retry a read-only update poll without interrupting other workers."""


class BotNotConnected(ValueError):
    """The request never reached Telegram. Read/write timeouts are ambiguous."""

    delay: int = 5


class FilmNotice(ValueError):
    """Safe explanation for the owner of an acceptance card."""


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
        return Package.read(self.file_bytes(attachment, MAX_PACKAGE), archive=name.endswith(".zip"))

    def file_bytes(self, attachment: Document, limit: int) -> bytes:
        size = attachment.get("file_size")
        if isinstance(size, int) and size > limit:
            raise StudioError("附件超过大小上限。")
        meta = document(
            self.call("getFile", {"file_id": string_field(attachment, "file_id")})
        )
        path = meta.get("file_path")
        if not isinstance(path, str) or not all(
            re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", segment)
            for segment in path.split("/")
        ):
            raise SkillError("Telegram 返回了无法使用的文件地址。")
        return download(self.file_base + path, limit)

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
                    if method == "getUpdates" and response.status_code >= 500:
                        raise PollUnavailable("Telegram temporarily unavailable")
                    raise ValueError("Bot API refused the request")
                data = load_document(response.content)
                if data.get("ok") is not True:
                    raise ValueError("Bot API reported failure")
                return data["result"]
        except httpx.HTTPError as exc:
            if method == "getUpdates":
                raise PollUnavailable("Bot transport unavailable") from None
            if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                raise BotNotConnected("Bot connection unavailable") from None
            raise ValueError("Bot transport unavailable") from None


def studio_attachment(msg: Document) -> object:
    photos = msg.get("photo")
    if msg.get("caption") == "/studio asset" and isinstance(photos, list) and photos:
        return next(reversed(cast(list[object], photos)))
    return msg.get("document", msg.get("video"))


class Gateway:
    def __init__(
        self,
        db: Database[Document],
        cfg: Config,
        policy: Management,
        access: Access,
        bot: Bot,
        supervisor: Supervisor | None = None,
    ):
        self.db: Database[Document] = db
        self.cfg: Config = cfg
        self.policy: Management = policy
        self.access: Access = access
        self.bot: Bot = bot
        self.supervisor: Supervisor | None = supervisor
        self.conversational: bool = False
        for records in (db.team_requests, db.workflow_runs):
            _ = records.create_index("login_alert.next", sparse=True)
        _ = db.studio_jobs.create_index(
            [("bot", 1), ("state", 1), ("created", 1)],
            partialFilterExpression={"action": "render"}, name="studio_progress",
        )
        _ = db.studio_jobs.create_index(
            [("bot", 1), ("state", 1)],
            partialFilterExpression={"action": "library", "sequence_id": {"$exists": True}},
            name="studio_group_progress",
        )
        _ = db.studio_jobs.create_index(
            [("bot", 1), ("repair_alert", 1)], partialFilterExpression={"repair_alert": True},
            name="studio_repairs",
        )
        _ = db.bot_jobs.create_index([("bot_id", 1), ("done", 1)])
        _ = db.bot_jobs.create_index([("bot_id", 1), ("chat", 1), ("project", 1), ("run_id", 1)],
                                     partialFilterExpression={"schedule_key": {"$exists": True}}, name="scheduled_final_recipient")
        _ = db.bot_commands.create_index([("bot_id", 1), ("status", 1), ("number", 1)])
        _ = db.bot_commands.create_index([("bot_id", 1), ("send_after", 1)], partialFilterExpression={"send_after": {"$exists": True}})
        _ = db.bot_commands.create_index(
            [("bot_id", 1), ("chat", 1), ("number", 1), ("status", 1), ("send_after", 1)],
            name=_CHAT_ORDER_INDEX, partialFilterExpression=_PENDING_REPLY,
        )

    def enable_dialogue(self) -> None:
        """Enable the durable text inbox when its consumer is running."""
        self.conversational = True
        for collection in (self.db.bot_commands, self.db.bot_jobs):
            _ = collection.create_index(
                [
                    ("bot_id", 1),
                    ("chat", 1),
                    ("project", 1),
                    ("principal", 1),
                    ("workspace_key", 1),
                    ("number", -1),
                ],
                name="conversation_turns",
            )
        _ = self.db.bot_commands.create_index(
            [("bot_id", 1), ("dialog_time", 1), ("number", 1)],
            name="dialogue_inbox",
            partialFilterExpression={"status": {"$in": list(dialogue.PENDING)}},
        )
        _ = self.db.studio_jobs.create_index(
            [
                ("workspace", 1),
                ("project_id", 1),
                ("principal_id", 1),
                ("bot", 1),
                ("chat", 1),
                ("created", -1),
            ],
            name="conversation_studio",
        )
        _ = self.db.bot_deliveries.create_index(
            [("chat_id", 1), ("message_id", 1)],
            partialFilterExpression={"message_id": {"$exists": True}},
            name="conversation_replies",
        )

    def dialogue_button(self, callback: Document) -> None:
        match = dialogue.TOKEN.fullmatch(str(callback.get("data", "")))
        sender, msg = callback.get("from"), callback.get("message")
        if (
            not match
            or not is_document(sender)
            or not is_document(msg)
            or not isinstance(callback.get("id"), str)
        ):
            return
        chat = sender.get("id")
        room, origin = msg.get("chat"), msg.get("from")
        number = msg.get("message_id")
        if (
            type(chat) is not int
            or type(number) is not int
            or not is_document(room)
            or room.get("type") != "private"
            or sender.get("is_bot") is not False
            or room.get("id") != chat
            or not is_document(origin)
            or origin.get("id") != self.access.bot_id
        ):
            return
        token, choice = match.groups()
        notice = "确认已失效或已处理。请重新核对当前项目和方案。"
        try:
            ctl = self.control(chat)
            project, _ = self.chat_preferences(ctl, chat, ctl.projects())
            rows = self.db.bot_commands
            binding: Document = {
                "bot_id": self.access.bot_id,
                "chat": chat,
                "principal": ctl.actor.principal,
                "offer.token": token,
            }
            row = rows.find_one({**binding, "status": "PREPARED"})
            if not row:
                # A completed storyboard is a Bot notification, not a user turn.
                sent = self.db.bot_deliveries.find_one(
                    {
                        "chat_id": chat,
                        "message_id": number,
                        "status": "SENT",
                        **{f"board.{k}": v for k, v in binding.items()},
                    }
                )
                if sent:
                    row = document(sent["board"])
                    row.update(number=number, prefs={})
            if not row or not self.db.bot_deliveries.find_one(
                {
                    "_id": self.delivery_id(string_field(row, "_id")),
                    "chat_id": chat,
                    "status": "SENT",
                    "message_id": number,
                }
            ):
                raise ValueError("Unbound callback")
            if dialogue.verify(ctl, row) != project:
                notice = "请切回原项目，再使用该项目的确认卡片。"
                raise ValueError("Different selected project")
            offer = document(row["offer"])
            shoot = None
            if "expires" not in offer:
                intent = dialogue.Intent.model_validate(offer["intent"])
                shoot = _video_shoot(ctl, project, intent)
            if not _offer_valid(offer, shoot):
                notice = "确认已过期，请重新发起操作。"
                raise ValueError("Expired or invalid offer")
            if shoot:
                if Desk(ctl, project).find(shoot).get("look_next"):
                    notice = "这版已结束，请使用最新的定妆或预演卡。"
                    raise ValueError("Superseded offer")
                if rows.find_one({
                    **dialogue.scope(row), "shoot": shoot,
                    "decision": {"$in": ["cancel", "edit"]},
                    "dialog_time": {"$gte": offer["issued"]},
                }):
                    notice = "这版开拍确认已取消或进入修改。请重新核对分镜。"
                    raise ValueError("Withdrawn video confirmation")
            elif rows.find_one(
                {
                    "bot_id": self.access.bot_id,
                    "chat": chat,
                    "number": {"$gt": row["number"]},
                    "$or": [
                        {"command": {"$in": ["/use", "/chat_reset", "/studio"]}},
                        {"dialog_epoch": {"$exists": True}},
                    ],
                }
            ):
                raise ValueError("A newer conversation superseded this offer")
            # A Telegram message ID is unique in this private chat. Competing
            # clicks on the same keyboard therefore share one durable request.
            follow: Document = {
                **dialogue.scope(row),
                "_id": f"{self.access.bot_id}/{chat}/{number}",
                "number": number,
                "prefs": row["prefs"],
                "project": project,
                "reply_project": project,
                "command": "",
                "dialog_epoch": row["dialog_epoch"],
                "decision": choice,
                **({"shoot": shoot} if shoot else {}),
                "approved_offer": offer,
                "status": "DIALOG_QUEUED",
                "prompt": "确认" if choice == "ok" else choice,
                "dialog_time": time.time(),
            }
            _ = rows.insert_one(follow)
            notice = {
                "ok": "已收到确认，正在核对并执行。",
                "cancel": "已取消本次操作。",
                "edit": "请直接回复修改要求。",
            }[choice]
        except DuplicateKeyError:
            notice = "这张卡片已经处理过，请查看私聊回执。"
        except (PermissionError, ValueError, KeyError):
            pass
        with suppress(ValueError):
            _ = self.bot.call(
                "answerCallbackQuery",
                {"callback_query_id": callback["id"], "text": notice},
            )

    def dialogue_next(self) -> bool:
        rows = self.db.bot_commands
        row = rows.find_one_and_update(
            {"bot_id": self.access.bot_id, "status": {"$in": list(dialogue.PENDING)}},
            {"$set": {"status": "DIALOG_APPLYING"}},
            sort=[("dialog_time", 1), ("number", 1)],
        )
        if not row:
            return False
        source = string_field(row, "_id")
        chat = int(str(row["chat"]))
        number = int(str(row["number"]))
        address: Document = {
            "chat_id": chat,
            "reply_parameters": {"message_id": number},
        }

        def respond(text: str) -> Document:
            return _command_reply(address, "", text)

        fields: Document = {}
        turn: Document = {"user": str(row.get("prompt", ""))[:1800]}
        result_ref: Document | None = None
        try:
            check_running()
            ctl = self.control(chat)
            project = dialogue.verify(ctl, row)
            if row["status"] == "DIALOG_APPLYING":
                raise StudioError(
                    "上次对话处理中断。为避免重复执行，请先查进度，再决定是否继续。"
                )
            if row.get("decision") in ("edit", "cancel"):
                reply = respond(
                    "请直接告诉我想改哪一部分。原方案已保留。"
                    if row["decision"] == "edit"
                    else "已取消本次确认，未执行操作。"
                )
            else:
                approved = (
                    document(row["approved_offer"])
                    if row.get("decision") == "ok"
                    else None
                )
                if approved:
                    intent = dialogue.Intent.model_validate(approved["intent"])
                else:
                    intent = dialogue.decide(ctl, row)
                check_running()
                ctl = self.control(chat)
                if (
                    not rows.find_one({"_id": source, "status": "DIALOG_APPLYING"})
                    or dialogue.verify(ctl, row) != project
                ):
                    raise PermissionError("Request withdrawn")
                selected, _ = self.chat_preferences(ctl, chat, ctl.projects())
                superseded = not row.get("shoot") and rows.find_one(
                    {
                        "bot_id": row["bot_id"],
                        "chat": chat,
                        "number": {"$gt": number},
                        "command": {"$in": ["/chat_reset", "/use"]},
                    },
                    {"_id": 1},
                )
                if selected != project or superseded:
                    raise StudioError("已切换项目或话题，之前的对话没有继续执行。")
                question, seal = dialogue.review(ctl, row, intent)
                shoot = _video_shoot(ctl, project, intent) if question else None
                if approved and (
                    not question
                    or approved["seal"] != seal
                    or approved["summary"] != question
                    or not _offer_valid(approved, shoot)
                ):
                    raise StudioError("方案已发生变化或确认已过期，请重新核对。")
                if question and not approved:
                    preparing = shoot and Desk(ctl, project).find(shoot).get("preparation_for")
                    validity = _SHOOT_VALIDITY if shoot else "15 分钟内有效。"
                    if preparing:
                        validity = "仅确认定妆图。视频须另行确认，此卡在原项目内使用。"
                    reply = respond(f"{project} · 请确认操作\n{question}\n{validity}")
                    fields["offer"] = _confirmation(
                        reply, intent, question, seal,
                        "确认定妆（计费）" if preparing else "确认开拍（计费）" if shoot else "确认执行", shoot=shoot,
                    )
                    if intent.action in ("pick", "pitches"):
                        turn.update(operation=intent.action, args=intent.args)
                    elif intent.action not in dialogue.ADMIN:
                        turn["proposal"] = question[:800]
                elif intent.action == "answer":
                    reply = respond(intent.reply or "请再具体说明一下你想继续的内容。")
                    turn["answer"] = str(reply.get("text", ""))[:2400]
                else:
                    result, cmd, args = self.perform_dialogue(ctl, row, intent)
                    turn.update(dialogue.remember(cmd, args, result))
                    if cmd == "/use":
                        turn = {}
                        fields.update(
                            command=cmd,
                            target=args,
                            reply_project=args,
                            workspace_key=ProjectWorkers.key(
                                args, ctl.context(args).project
                            ),
                        )
                    if cmd in ("/skills", "/projects"):
                        fields["command"] = cmd
                    if cmd[1:] in dialogue.ADMIN or (
                        cmd in ("/schedule", "/schedules")
                        and args.split()[:1] == ["shared"]
                    ):
                        fields["admin_reply"] = True
                    if self.db.bot_jobs.find_one(
                        {
                            "_id": f"tg-{self.access.bot_id}-{chat}-{number}",
                            "final_only": True,
                        },
                        {"_id": 1},
                    ):
                        _ = rows.update_one(
                            {"_id": source, "status": "DIALOG_APPLYING"},
                            {"$set": {"status": "FINAL_ONLY", "turn": turn},
                             "$unset": {"prompt":"","approved_offer":"","upload":""}},
                        )
                        return True
                    reply = _command_reply(
                        address, cmd, result, raw=row.get("raw_reply") is True, run=args
                    )
                    if cmd == "/studio" and args.startswith("library director ") and not row.get("raw_reply"):
                        reply = respond("已交给导演。完成后会在这里回复，原版保留。")
                    if cmd == "/studio" and not row.get("raw_reply") and args.startswith("show "):
                        desk = Desk(ctl, project)
                        self.recovery_card(desk, desk.find(args[5:].strip()), chat, reply)
                    if cmd == "/result" and is_document(result):
                        result_ref = {
                            "run": args,
                            "evidence_sha256": _result_evidence(result),
                            "raw": row.get("raw_reply") is True,
                            "page": 1,
                        }
        except (
            StudioError,
            ProjectDataDenied,
            ProductConflict,
            ScheduleConflict,
            SkillError,
        ) as exc:
            reply = respond(str(exc))
        except WaitingMaster:
            reply = respond(
                "主控模型暂不可用，未创建任务。建议稍后重发这条消息一次，或用 /help 查看命令。若仍失败，请管理员检查主备模型登录。"
            )
        except ProjectLimitReached:
            reply = respond("已达项目额度，请在额度恢复后重试。")
        except (
            PermissionError,
            ValueError,
            KeyError,
            OSError,
            ResourceBusy,
            RecoveryError,
            VerifierError,
            ResultVerificationError,
        ):
            reply = respond(
                "这一步未能完成，请核对权限、资料等级与当前状态。没有自动重试。"
            )
        _ = rows.update_one(
            {"_id": source, "status": "DIALOG_APPLYING"},
            {
                "$set": {**fields, "turn": turn},
                "$unset": {"upload": "", "prompt": "", "approved_offer": ""},
            },
        )
        _ = self.prepare(source, reply, result_ref=result_ref)
        return True

    def perform_dialogue(
        self, ctl: Control, row: Document, intent: dialogue.Intent
    ) -> tuple[object, str, str]:
        project = dialogue.verify(ctl, row)
        chat = int(str(row["chat"]))
        number = int(str(row["number"]))
        cmd, args = "/" + intent.action, intent.args.strip()
        prefs = document(row["prefs"])
        if cmd == "/studio":
            operation, _, rest = args.partition(" ")
            desk = Desk(ctl, project)
            media = row.get("media")
            if media:
                if operation not in ("analyze", "asset", "first", "reference") or (
                    operation == "analyze" and media != "video"
                ):
                    raise StudioError("请说明希望登记素材、分析视频还是用附件做分镜。")
                if operation == "first" and media != "image":
                    raise StudioError("首帧需要图片。")
                payload = self.bot.file_bytes(document(row["upload"]), MAX_UPLOAD)
                if operation in ("asset", "analyze"):
                    return (
                        receipt(
                            desk.submit(
                                operation,
                                f"tg/{self.access.bot_id}/{chat}/{number}",
                                chat=chat,
                                bot=self.access.bot_id,
                                payload=payload,
                            )
                        ),
                        cmd,
                        operation,
                    )
                if not rest.startswith("@ ") or not rest[2:].strip():
                    raise StudioError("请描述希望用这份附件拍摄的画面。")
                item = desk.submit(
                    "asset",
                    f"attachment/{self.access.bot_id}/{chat}/{number}",
                    payload=payload,
                )
                key = string_field(item, "_id")
                args = f"{operation} {key} {rest[2:]}"
                for _ in range(30):
                    current = desk.find(key)
                    if current["state"] in ("done", "failed", "cancelled", "inspect"):
                        break
                    time.sleep(1)
                if desk.find(key)["state"] != "done":
                    raise StudioError(
                        f"附件登记尚未成功，未创建分镜。请查看 /studio show {key}"
                    )
            if operation == "render" or (
                operation == "library"
                and rest.split()[:1] in (["produce"], ["preview"], ["approve"])
            ):
                args = args.removesuffix(" CONFIRM") + " CONFIRM"
        elif cmd == "/task":
            args = "public " + args
        elif cmd == "/manage":
            result = edit_project(
                ctl,
                project,
                args,
                f"manage-{self.access.bot_id}-{chat}-{number}",
                workspace=string_field(row, "workspace_key"),
                started=int(str(row["dialog_epoch"])),
            )
            return result, cmd, args
        result = self.command(
            ctl,
            chat,
            number,
            project,
            prefs,
            cmd,
            args,
            {"message": {}},
            _assignment(cmd, args),
        )
        return result, cmd, args

    def delivery_id(self, key: str) -> str:
        return f"{self.access.bot_id}/{key}"

    def recover_sends(self) -> None:
        """Called once under the exclusive bot lock, before any sends can start."""
        _ = self.db.bot_deliveries.update_many(
            {"_id": {"$regex": f"^{self.access.bot_id}/"}, "status": "SENDING"},
            {"$set": {"status": "UNKNOWN"}},
        )

    def deliver(
        self, key: str, payload: Document, *, receipt_only: bool = False,
        board: Document | None = None,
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
        recovery = fields.pop("_recovery", None)
        method = string_field(fields, "method")
        del fields["method"]
        if (
            method == "sendMessage"
            and "drive.google.com/" in str(fields.get("text", "")).lower()
        ):
            fields["link_preview_options"] = {"is_disabled": True}
        try:
            result = self.bot.call(method, fields)
        except (BotRateLimited, BotNotConnected) as exc:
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
                    **({"board": board} if board else {}),
                    **({"recovery": recovery} if recovery else {}),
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

    def help_text(self, ctl: Control, chat: int) -> str:
        text = _command_help(ctl, chat)
        if self.supervisor and self.supervisor.binding.permits(self.access, chat) and self.supervisor.enabled():
            text += "\n\n" + SUPERVISOR_HELP
        return text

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

    def message(self, update: Document, *, defer_reply: bool = False) -> None:
        if is_document(callback := update.get("callback_query")):
            if self.conversational and str(callback.get("data", "")).startswith(
                "talk/"
            ):
                self.dialogue_button(callback)
            elif str(callback.get("data", "")).startswith("film/"):
                self.film_button(callback)
            else:
                self.weekly_pick_button(callback)
            return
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
        attachment = studio_attachment(msg)
        media = ""
        photos = msg.get("photo")
        if self.conversational and isinstance(photos, list) and photos:
            attachment = cast(list[object], photos)[-1]
        if is_document(attachment):
            caption = msg.get("caption")
            if not isinstance(caption, str) or caption.strip() not in (
                "/skill_install",
                "/studio analyze",
                "/studio asset",
            ):
                if not self.conversational or (
                    isinstance(caption, str) and caption.strip().startswith("/")
                ):
                    return
                mime = str(attachment.get("mime_type", ""))
                if "video" in msg or mime.startswith("video/"):
                    media="video"
                elif photos or mime.startswith("image/"):
                    media="image"
                else:
                    return
                caption=caption or "请先登记这份素材"
            text = caption
        if not isinstance(text, str) or not text.strip():
            return
        if not is_document(attachment) and self.film_feedback(
            control, chat, number, msg, text
        ):
            return
        if (self.supervisor and msg.get("text") and not is_document(attachment)
                and self.supervisor.route(msg, chat, number, self.access)):
            return
        source = f"{self.access.bot_id}/{chat}/{number}"
        signed = text + "\0" + str(attachment.get("file_unique_id", attachment.get("file_id"))) if is_document(attachment) else text
        signature = hashlib.sha256(signed.encode()).hexdigest()
        projects = control.projects()
        project, prefs = self.chat_preferences(control, chat, projects)
        body = text.strip()
        wrapper = body.split(maxsplit=1)
        raw = wrapper[0].lower() == "/json" or (not body.startswith("/") and raw_request(body))
        if wrapper[0].lower() == "/json":
            body = wrapper[1] if len(wrapper) == 2 else "/project"
        parts = body.split(maxsplit=1)
        cmd, args = parts[0], parts[1].strip() if len(parts) > 1 else ""
        if (
            self.conversational
            and not media
            and body in ("新话题", "重新开始对话", "清空对话")
        ):
            cmd, args = "/chat_reset", ""
        if (
            not media
            and not cmd.startswith("/")
            and is_document(prefs.get("topic_edit"))
        ):
            cmd, args = "/topic", "reply " + body
        elif (
            self.conversational
            and not media
            and not cmd.startswith("/")
            and (local := dialogue.local(control, projects, body))
        ):
            cmd, args = local
        elif (
            not media
            and not cmd.startswith("/")
            and project_question(body, project)
            and (
                not self.conversational
                or (
                    not msg.get("reply_to_message")
                    and re.search(
                        r"项目.*(?:介绍|描述|用途|设置|配置|分工|是干什么|做什么|有哪些)|(?:介绍|描述|列出|查看).{0,8}项目|(?:worker|woker|定时任务|定时计划|工作流).*(?:有哪些|是什么|分工|配置)",
                        body,
                        re.IGNORECASE,
                    )
                    and not re.search(
                        r"建议|讨论|分析|创意|想法|怎么办|怎么改|可以|可否|优化|改进|换一批|看看这|进度|修改|更改|取消|暂停|继续",
                        body,
                    )
                )
            )
        ):
            cmd, args = "/project", ""
        if not cmd.startswith("/"):
            # Pin the grade for retries of an interrupted plain-text message.
            prefs["data_class"] = DEFAULT_TASK_DATA_CLASS
        prefs["raw_reply"] = raw
        address: Document = {
            "chat_id": chat,
            "reply_parameters": {"message_id": number},
        }
        install = cmd == "/skill_install" and bool(project) and (bool(args) or is_document(attachment))
        rejected_install: str | None = None
        assignment = _assignment(cmd, args)
        reply_project = _reply_project(cmd, args, project, assignment)
        record: Document = {
            "_id": source, "hash": signature, "status": "STARTED", "project": project,
            "prefs": prefs, "bot_id": self.access.bot_id, "chat": chat, "number": number,
            "principal": control.actor.principal, "command": cmd if cmd.startswith("/") else "",
            "target": args if cmd == "/use" else "",
            "reply_project": reply_project, "raw_reply": raw,
        }
        if cmd in ("/schedule", "/schedules") and args.split()[:1] == ["shared"]:
            record["admin_reply"] = True
        if reply_project in projects:
            try:
                workspace = control.config(reply_project).projects[reply_project].project
            except (PermissionError, ValueError):
                pass
            else:
                record["workspace_key"] = ProjectWorkers.key(reply_project, workspace)
        if cmd == "/chat_reset":
            record["reset_at"] = time.time()
        conversational = (
            self.conversational
            and not cmd.startswith("/")
            and bool(project)
            and "workspace_key" in record
        )
        if conversational:
            record.update(
                status="DIALOG_QUEUED",
                prompt=body,
                dialog_epoch=epoch(),
                dialog_time=time.time(),
            )
            if media and is_document(attachment):
                record.update(
                    media=media,
                    upload={
                        k: attachment[k]
                        for k in ("file_id", "file_size")
                        if k in attachment
                    },
                )
            quote = msg.get("reply_to_message")
            if is_document(quote) and isinstance(quote.get("message_id"), int):
                actor = quote.get("from")
                record.update(
                    anchor=quote["message_id"],
                    anchor_bot=is_document(actor)
                    and actor.get("id") == self.access.bot_id,
                )
        manage = cmd == "/manage" and bool(project) and control.actor.admin and len(args.split(maxsplit=2)) == 3
        if manage:
            try:
                check_running()
            except EmergencyStop:
                manage = False
                rejected_install = "控制器已暂停，配置未获受理。"
        if manage:
            record.update(status="MANAGE_QUEUED", manage_epoch=epoch(), instruction=args)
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
            if install or manage or conversational:
                return
        except DuplicateKeyError:
            row = self.db.bot_commands.find_one({"_id": source, "hash": signature})
            if not row or row["status"] in ("FINAL_ONLY", "RESTORED", "WITHDRAWN", *dialogue.PENDING, "INSTALL_QUEUED", "INSTALL_APPLYING", "MANAGE_QUEUED", "MANAGE_APPLYING"):
                return
            if row.get("principal", control.actor.principal) != control.actor.principal:
                return
            if not parts[0].startswith("/"):
                if row.get("command") == "/project":
                    cmd, args = "/project", ""
                elif row.get("command") == "/topic":
                    cmd, args = "/topic", "reply " + body
                else:
                    cmd, args = parts[0], parts[1] if len(parts) > 1 else ""
            if "bot_id" not in row:
                _ = self.db.bot_commands.update_one(
                    {"_id": source, "bot_id": {"$exists": False}},
                    {"$set": {key: record[key] for key in ("bot_id", "chat", "number", "principal", "command", "target")}},
                )
            if row["status"] == "PREPARED":
                if not defer_reply:
                    self.replay(row, chat, cmd, args)
                elif "send_after" not in row:
                    # A re-polled update may refer to an old outbox entry without its due time.
                    receipt = self.db.bot_deliveries.find_one({"_id": self.delivery_id(source)}, {"status": 1, "retry_at": 1})
                    if not receipt or receipt["status"] == "RETRY":
                        _ = self.db.bot_commands.update_one(
                            {"_id": source, "status": "PREPARED", "send_after": {"$exists": False}},
                            {"$set": {"send_after": (receipt or {}).get("retry_at", time.time())}},
                        )
                return
            if cmd.startswith("/") and cmd not in ("/fix", "/task", "/deliver", "/result", "/retry_post"):
                reply = {
                    **address,
                    "method": "sendMessage",
                    "text": "此指令已被领取。请通过状态或审批记录核对执行结果。",
                }
                if cmd == "/permissions":
                    reply["text"] = "此指令已被领取，请发送 /permissions 核对当前权限。"
                if (prepared := self.prepare(source, reply, receipt_only=True)) and not defer_reply:
                    self.replay(prepared, chat, cmd, args)
                return
            project = string_field(row, "project")
            prefs = document(row["prefs"])
        result_ref: Document | None = None
        page = 1
        try:
            if cmd in ("/project", "/result"):
                options = args.split()
                if cmd == "/project" and options:
                    page = int(args)
                elif cmd == "/result" and len(options) == 2:
                    args, page = options[0], int(options[1])
                if not 1 <= page <= 100000:
                    raise ValueError("Invalid page")
            result = rejected_install or self.command(
                control, chat, number, project, prefs, cmd, args, update, assignment
            )
            if self.conversational and (turn := dialogue.remember(cmd, args, result)):
                _ = self.db.bot_commands.update_one(
                    {"_id": source, "status": "STARTED"}, {"$set": {"turn": turn}}
                )
            if self.db.bot_jobs.find_one({"_id": f"tg-{self.access.bot_id}-{chat}-{number}", "final_only": True}, {"_id": 1}):
                _ = self.db.bot_commands.update_one({"_id": source, "status": "STARTED"}, {"$set": {"status": "FINAL_ONLY"}})
                return
            reply = _command_reply(address, cmd, result, raw=raw, page=page, run=args)
            if cmd == "/studio" and not raw and args.startswith("show "):
                desk = Desk(control, project)
                self.recovery_card(desk, desk.find(args[5:].strip()), chat, reply)
            if cmd == "/result" and is_document(result) and (reply["method"] == "sendDocument" or page > 1 or "\n\n继续阅读：" in str(reply.get("text", ""))):
                result_ref = {"run": args, "evidence_sha256": _result_evidence(result), "raw": raw, "page": page}
        except (StudioError, SkillError, ProjectDataDenied, ProductConflict, ScheduleConflict, SiteCapacity, SitePermissionsBusy) as exc:
            reply = {**address, "method": "sendMessage", "text": str(exc)}
        except ProjectLimitReached as exc:
            reply = {**address, "method": "sendMessage", "text": "已达项目限额 " + exc.resource + "，请在额度恢复后重试。"}
        except (ValueError, PermissionError, KeyError):
            reply = {**address, "method": "sendMessage", "text": _DENIED}
        is_task = cmd in ("/fix", "/task", "/deliver") or not cmd.startswith("/")
        if (prepared := self.prepare(source, reply, result_ref=result_ref)) and not defer_reply:
            self.replay(prepared, chat, cmd, args, verified_reply=reply, initial_draft=is_task)

    def prepare(
        self, source: str, reply: Document, *, receipt_only: bool = False, result_ref: Document | None = None,
    ) -> Document | None:
        fields: Document = {"status": "PREPARED", "reply": reply, "send_after": time.time(), "receipt_only": receipt_only}
        if result_ref is not None:
            fields["result_ref"] = result_ref
            if is_document(attachment := reply.get("document")):
                fields["reply"] = {**reply, "document": {"filename": attachment["filename"]}}
            else:
                fields["reply"] = {**reply, "text": ""}
        return self.db.bot_commands.find_one_and_update(
            {"_id": source, "status": {"$in": ["STARTED", "INSTALL_QUEUED", "INSTALL_APPLYING", "MANAGE_APPLYING", "DIALOG_APPLYING"]}},
            {"$set": fields}, return_document=ReturnDocument.AFTER,
        )

    def send_command(self, source: str, reply: Document, *, receipt_only: bool = False) -> str:
        delivered = self.deliver(source, reply, receipt_only=receipt_only)
        if delivered == "SENDING":
            return delivered
        update: Document = {"$unset": {"send_after": ""}}
        if delivered == "RETRY":
            receipt = self.db.bot_deliveries.find_one({"_id": self.delivery_id(source)}, {"retry_at": 1}) or {}
            update = {"$set": {"send_after": receipt.get("retry_at", time.time() + 2)}}
        _ = self.db.bot_commands.update_one({"_id": source, "status": "PREPARED"}, update)
        return delivered

    def replay(
        self, row: Document, chat: int, cmd: str, args: str | None, *, verified_reply: Document | None = None,
        initial_draft: bool = False,
    ) -> None:
        source = string_field(row, "_id")
        number = row.get("number")
        if isinstance(number, int) and self.db.bot_commands.find_one(
            {"bot_id": self.access.bot_id, "chat": chat, "number": {"$lt": number}, **_PENDING_REPLY},
            {"_id": 1}, hint=_CHAT_ORDER_INDEX,
        ):
            return
        registered = self.access.telegram.get(str(chat))
        principal = str(row.get("principal", registered.principal if registered else ""))
        selected = string_field(row, "project")
        unknown_target = "reply_project" not in row and args is None and cmd in ("/members", "/new", "/assign", "/unassign")
        if "reply_project" in row:
            project = string_field(row, "reply_project")
            if project and cmd in ("/assign", "/unassign"):
                # Earlier receipts stored everything up to the first ASCII space.
                # Their first whitespace-delimited token is the executed project.
                project = project.split(maxsplit=1)[0]
        else:
            project = "" if unknown_target else _reply_project(cmd, args or "", selected, _assignment(cmd, args or ""))
        lock_project = selected if cmd == "/skills" else project
        lock = (
            membership_access(principal, lock_project, shared=cmd != "/projects")
            if lock_project or cmd == "/projects" else nullcontext()
        )
        with lock:
            if not self.db.bot_commands.find_one({"_id": source, "status": "PREPARED"}, {"_id": 1}):
                return
            if "result_ref" in row and verified_reply is None:
                receipt = self.db.bot_deliveries.find_one({"_id": self.delivery_id(source)}, {"status": 1, "retry_at": 1})
                if receipt and receipt["status"] != "RETRY":
                    if receipt["status"] != "SENDING":
                        _ = self.db.bot_commands.update_one({"_id": source}, {"$unset": {"send_after": ""}})
                    return
                if receipt and float(str(receipt["retry_at"])) > time.time():
                    # A prior process may have saved the 429 before updating the command.
                    _ = self.db.bot_commands.update_one(
                        {"_id": source, "status": "PREPARED"}, {"$set": {"send_after": receipt["retry_at"]}}
                    )
                    return
            try:
                control = self.control(chat)
                if principal != control.actor.principal:
                    raise PermissionError("Chat identity changed")
                reply = document(row["reply"])
                address: Document = {"chat_id": chat, "reply_parameters": reply.get("reply_parameters", {})}
                if cmd in ("/help", "/start"):
                    reply = _command_reply(address, cmd, self.help_text(control, chat))
                elif cmd == "/projects":
                    reply = _command_reply(address, cmd, _project_list(control, control.projects()), raw=row.get("raw_reply") is True)
                elif cmd == "/skills":
                    reply = _command_reply(address, cmd, _skill_list(control, selected), raw=row.get("raw_reply") is True)
                elif reply.get("text") != _DENIED:
                    if cmd in _ADMIN_COMMANDS or row.get("admin_reply") is True:
                        control.admin()
                    if unknown_target:
                        # Older scheduled admin replies did not persist their target.
                        check = "/projects 查看项目列表" if cmd == "/new" else "/members <项目> 核对成员名单"
                        reply = _command_reply(address, cmd, f"旧管理回执缺少目标项目。请使用 {check}。")
                    if project:
                        workspace = control.config(project).projects[project].project
                        if "workspace_key" in row and row["workspace_key"] != ProjectWorkers.key(project, workspace):
                            raise PermissionError("Project workspace changed")
                    if is_document(ref := row.get("result_ref")):
                        reply = verified_reply or _referenced_reply(control, project, chat, address, ref)
            except (ValueError, PermissionError):
                _ = self.db.bot_jobs.update_one(
                    {"_id": f"tg-{self.access.bot_id}-{chat}-{number}", "done": {"$ne": True}},
                    {"$set": {"done": True, "delivery_status": "MEMBERSHIP_REVOKED"}},
                )
                _ = self.db.bot_deliveries.update_one(
                    {"_id": self.delivery_id(source), "status": "RETRY"}, {"$set": {"status": "WITHHELD"}}
                )
                _ = self.db.bot_commands.update_one({"_id": source, "status": "PREPARED"}, {"$set": {"status": "WITHDRAWN"}, "$unset": {"send_after": ""}})
                return
            delivered = self.send_command(source, reply, receipt_only=row.get("receipt_only") is True)
            if initial_draft and delivered == "SENT":
                number = row["number"]
                if self.db.bot_jobs.find_one({"_id": f"tg-{self.access.bot_id}-{chat}-{number}", "done": {"$ne": True}}, {"_id": 1}):
                    _ = self.deliver(f"draft/{chat}/{number}", {"method": "sendMessageDraft", "chat_id": chat,
                                                              "draft_id": number, "text": "正在核对任务状态。"})

    def manage_next(self) -> bool:
        rows = self.db.bot_commands
        row = rows.find_one_and_update(
            {"bot_id": self.access.bot_id, "status": {"$in": ["MANAGE_QUEUED", "MANAGE_APPLYING"]}},
            {"$set": {"status": "MANAGE_APPLYING"}}, sort=[("number", 1), ("_id", 1)],
        )
        if row is None:
            return False
        source = string_field(row, "_id")
        chat = TypeAdapter(int).validate_python(row["chat"])
        try:
            ctl = self.control(chat)
            if row["principal"] != ctl.actor.principal:
                raise PermissionError("Management identity changed")
            if row["status"] == "MANAGE_APPLYING":
                text = "上次配置操作中断。请用 /project 查看当前设置，再决定是否重新发送。"
            else:
                check_running()
                text = edit_project(ctl, string_field(row, "project"), string_field(row, "instruction"),
                                    f"manage-{self.access.bot_id}-{chat}-{row['number']}",
                                    workspace=string_field(row, "workspace_key"),
                                    started=TypeAdapter(int).validate_python(row["manage_epoch"]))
        except (ScheduleConflict, ProjectDataDenied) as exc:
            text = str(exc)
        except WaitingMaster:
            text = "主控模型暂不可用，请稍后再发送配置要求。"
        except ProjectLimitReached:
            text = "主控调用已达项目额度，请在额度恢复后重试。"
        except (PermissionError, ValueError, KeyError, OSError):
            text = "配置未获受理，请核对项目、Worker 或共享计划后重试。"
        reply: Document = {"chat_id": chat, "reply_parameters": {"message_id": row["number"]}, "method": "sendMessage",
                           "text": page_text(text, 1, "/project")}
        _ = self.prepare(source, reply)
        return True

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
                with membership_access(ctl.actor.principal, project):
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
        _ = self.prepare(source, reply)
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
        assignment: tuple[str, str] | None,
    ) -> object:
        pref_id = f"{self.access.bot_id}/{chat}"
        pref = {"_id": pref_id}
        if cmd in ("/help", "/start"):
            return self.help_text(ctl, chat)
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
            if assignment is None:
                return f"用法：{cmd} <项目> <Telegram 用户 ID 或用户标识>"
            name, recipient = assignment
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
                    "$unset": {"resource": "", "permission_view": "", "agent": "", "agent_role": "", "topic_edit": ""},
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
        if cmd == "/chat_reset" and self.conversational:
            return "已开始新话题。历史任务和制作记录保留，正在执行的工作不受影响。"
        if cmd == "/studio":
            msg = document(update.get("message", {}))
            attachment = studio_attachment(msg)
            def fetch() -> bytes:
                return self.bot.file_bytes(document(attachment), MAX_UPLOAD)
            if not self.access.bot_id:
                raise PermissionError("Missing bot")
            return Desk(ctl, project).telegram(args, chat, self.access.bot_id, number, fetch if is_document(attachment) else None)
        if cmd == "/manage":
            ctl.admin()
            return "用法：/manage worker <实例> <调整要求> 或 /manage schedule <共享计划名> <调整要求>。"
        if cmd == "/purpose":
            ctl.admin()
            if not args or len(args) > 1200:
                return "用法：/purpose <供项目成员和规划模型读取的公开用途说明，最多 1200 字>。"
            with membership_access(ctl.actor.principal, project, shared=True), action_window():
                key = ProjectWorkers.key(project, ctl.context(project).project)
                _ = ctl.db.project_briefs.update_one({"_id": key}, {"$set": {"purpose": args}}, upsert=True)
            return f"已更新 {project} 的项目用途。"
        if cmd == "/project":
            cfg = ctl.config(project)
            view = project_overview(ctl.db, cfg.context(project, "overview"), ctl.policy)
            defaults = cfg.gui_permissions(project)
            if defaults.browsers or defaults.desktops:
                permissions = project_permissions(cfg.permission_root(project), cfg.permission_project(project), defaults, None).permissions
                view["resources"] = {
                    **{k: ("可访问公开网站" if v.public_web else "按来源白名单") for k, v in permissions.browsers.items()},
                    **{k: "、".join(v) or "未开放应用" for k, v in permissions.desktops.items()},
                }
            else:
                view["resources"] = {}
            return view
        if cmd in ("/pitches", "/pick"):
            return choose(ctl, project, cmd, args)
        if cmd in ("/schedule", "/schedules"):
            return schedule_command(ctl, project, cmd, args)
        if cmd in ("/topic", "/topics"):
            return topic_command(ctl, project, pref_id, prefs, cmd, args)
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
                        "text": "/fix " + args if prefs.get("raw_reply") else original["text"],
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
                            "workspace_key": ProjectWorkers.key(project, ctx.project),
                            "bot_id": self.access.bot_id, "raw_reply": prefs.get("raw_reply") is True,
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
        if cmd == "/retry_post":
            words = args.split()
            if len(words) != 2 or not words[1].isascii() or not words[1].isdigit() or len(words[1]) > 2:
                return "用法：/retry_post <任务ID> <退稿编号>，例如 04。"
            shared_job = (self.db.bot_jobs.find_one({"bot_id": self.access.bot_id, "chat": chat, "project": project,
                          "run_id": words[0], "schedule_key": {"$exists": True}, "principal": ctl.actor.principal})
                          if ctl.actor.admin else None)
            owner = self.final_job_owner(shared_job, ctl, chat) if shared_job else ctl
            watched = owner.retry_post(project, words[0], words[1].zfill(2), request)
            shared_fields = {k: shared_job[k] for k in ("schedule_key", "schedule_owner", "schedule_instance", "run_id")} if shared_job else {}
            _ = self.db.bot_jobs.update_one({"_id": request}, {"$setOnInsert": {
                "chat": chat, "number": number, "project": project, "principal": ctl.actor.principal,
                "workspace_key": ProjectWorkers.key(project, ctl.context(project).project),
                "bot_id": self.access.bot_id, "kind": "team", "final_only": True, "watched_request": watched, **shared_fields,
            }}, upsert=True)
            return "已受理单篇重试。"
        if cmd == "/result":
            return _manual_result(ctl, project, args, chat)
        if cmd in ("/pause", "/resume", "/stop"):
            if cmd in ("/resume", "/stop") and ctl.actor.admin:
                shared = self.db.bot_jobs.find_one({
                    "bot_id": self.access.bot_id, "chat": chat, "project": project, "run_id": args,
                    "schedule_key": {"$exists": True}, "principal": ctl.actor.principal, "done": {"$ne": True},
                })
                if shared:
                    owner = self.final_job_owner(shared, ctl, chat)
                    current = owner.team(project, string_field(shared, "watched_request")).status()
                    if current["status"] == "paused" and "research_gap" in current:
                        return owner.task(project, args, "resume" if cmd == "/resume" else "cancel", telegram_chat=chat)
            return ctl.task(project, args, {"/stop": "cancel"}.get(cmd, cmd[1:]), telegram_chat=chat)
        if cmd == "/status" and not args:
            from core.emergency import stopped

            return {
                "project": project,
                "status": "stopped" if stopped() else "ready",
                "tasks": ctl.task_count(project),
            }
        if cmd == "/tasks":
            return ctl.tasks(project, summary=prefs.get("raw_reply") is not True)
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
            next_cursor = None
            if not args or (cmd == "/approvals" and args.startswith("next ")):
                items, next_cursor = _approval_page(ctl, project, args[5:] if args else None)
            else:
                items = [ctl.approval(project, args).show()]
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
            return {"approvals": items, "next": "/approvals next " + next_cursor} if next_cursor else items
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
        if cmd == "/deliver":
            parts = args.split(maxsplit=1)
            if len(parts) != 2 or parts[0] not in ("files", "report"):
                return "用法：/deliver files <要交付的文件及要求> 或 /deliver report <要交付的独立文字报告>。"
            grade_or_text = parts[1].split(maxsplit=1)
            if grade_or_text[0] in ("public", "internal", "restricted"):
                if len(grade_or_text) == 1:
                    return "请在资料等级后写明要交付的成品。"
                grade, objective = grade_or_text
            else:
                grade, objective = DEFAULT_TASK_DATA_CLASS, parts[1]
            task: Document = {"objective": objective, "deliverable_kind": parts[0], "data_class": grade}
        elif cmd == "/task":
            parts = args.split(maxsplit=1)
            if len(parts) != 2 or parts[0] not in ("public", "internal", "restricted"):
                return "用法：/task <public|internal|restricted> <任务说明>"
            task = {"objective": parts[1], "data_class": TypeAdapter(DataClass).validate_python(parts[0])}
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
            routed = TeamRequest.model_validate(task)
            if not prefs.get("agent_role") and not routed.kind and not routed.resources:
                product = ctl.products(project).match(routed)
                if product is not None:
                    routed = product.commission(routed)
            kind = routed.task_kind()
            role = prefs.get("agent_role") or (
                "engineer"
                if kind in ("small_change", "development", "bug")
                else "operator"
                if kind in ("browser", "desktop")
                else "researcher"
            )
            task["assignments"] = {str(role): prefs["agent"]}
        with membership_access(ctl.actor.principal, project, shared=True):
            status = ctl.submit(project, request, TeamRequest.model_validate(task), telegram_chat=chat)
            intake = self.db.team_requests.find_one({"_id": status["run_id"], "principal_id": ctl.actor.principal}, {"review_each_post": 1}) or {}
            _ = self.db.bot_jobs.update_one(
                {"_id": request},
                {
                    "$setOnInsert": {
                        "chat": chat,
                        "number": number,
                        "project": project,
                        "principal": ctl.actor.principal,
                        "workspace_key": ProjectWorkers.key(project, ctl.context(project, request).project),
                        "bot_id": self.access.bot_id,
                        "final_only": intake.get("review_each_post") is True,
                        "kind": "team", "raw_reply": prefs.get("raw_reply") is True,
                    }
                },
                upsert=True,
            )
        run = string_field(status, "run_id")
        intake = self.db.team_requests.find_one(
            {"_id": run, "principal_id": ctl.actor.principal, "project_id": project}, {"project_product": 1}
        ) or {}
        label = intake.get("project_product")
        return "已收到任务请求。" + (f"本次交付品：{label}。" if label else "") + "\n任务 " + run

    def routes(self, ctl: Control, chat: int, project: str) -> TelegramRoutes:
        return TelegramRoutes.model_validate(
            {
                "bot_id": self.access.bot_id,
                "users": {str(chat): ctl.config(project).projects[project]},
            }
        )

    def send_replies(self) -> None:
        """Drain ready chat heads fairly. A deferred head keeps its place through restarts."""
        due: Document = {"bot_id": self.access.bot_id, "status": "PREPARED", "send_after": {"$lte": time.time()}}
        if not self.db.bot_commands.find_one(due, {"_id": 1}, hint=[("bot_id", 1), ("send_after", 1)]):
            return
        pending: Document = {"bot_id": self.access.bot_id, **_PENDING_REPLY}
        batch = 32
        heads = self.db.bot_commands.aggregate([
            {"$match": pending},
            {"$sort": {"chat": 1, "number": 1}},
            {"$group": {"_id": "$chat", "status": {"$first": "$status"}, "due": {"$first": "$send_after"}}},
            {"$match": {"status": "PREPARED", "due": {"$lte": time.time()}}},
            {"$sort": {"due": 1, "_id": 1}},
            {"$limit": batch},
        ], hint=_CHAT_ORDER_INDEX)
        chats = deque(TypeAdapter(int).validate_python(row["_id"]) for row in heads)
        attempted: dict[int, str] = {}
        while chats and batch:
            chat = chats.popleft()
            row = self.db.bot_commands.find_one({**pending, "chat": chat}, sort=[("number", 1)], hint=_CHAT_ORDER_INDEX)
            if not row or row["status"] != "PREPARED" or float(str(row["send_after"])) > time.time():
                continue
            source = string_field(row, "_id")
            if attempted.get(chat) == source:
                continue
            attempted[chat] = source
            cmd = string_field(row, "command")
            target = row.get("target")
            self.replay(row, chat, cmd, target if isinstance(target, str) and target else None,
                        initial_draft=cmd in ("", "/task", "/deliver", "/fix") and not row.get("receipt_only"))
            batch -= 1
            chats.append(chat)

    def final_job_owner(self, job: Document, recipient: Control, chat: int) -> Control:
        if "schedule_key" not in job:
            return recipient
        recipient.admin()
        project, workspace = string_field(job, "project"), string_field(job, "workspace_key")
        if ProjectWorkers.key(project, recipient.context(project).project) != workspace:
            raise PermissionError("Recipient workspace changed")
        owner = string_field(job, "schedule_owner")
        instance = string_field(job, "schedule_instance")
        request = string_field(job, "watched_request")
        if not self.db.project_schedules.find_one({
            "_id": job["schedule_key"], "principal_id": owner, "project_id": project, "workspace": workspace,
            "instance": instance, "shared_caption": {"$type": "string"}, "final_chat": chat, "spec.task.data_class": "public",
        }, {"_id": 1}):
            raise PermissionError("Scheduled final delivery withdrawn")
        ctl = human_control(self.db, self.cfg, self.policy, self.access, owner, project, workspace)
        if not ctl or ctl.context(project, request).run_id != job["run_id"] or not self.db.team_requests.find_one({
            "_id": job["run_id"], "principal_id": owner, "project_id": project, "request_id": request, "review_each_post": True,
            "input.data_class": "public", "input.account_reads": {}, "schedule_day": request.removeprefix("daily-" + instance + "-"),
        }, {"_id": 1}):
            raise PermissionError("Scheduled run binding changed")
        return ctl

    def weekly_pick_button(self, callback: Document) -> None:
        sender, msg = callback.get("from"), callback.get("message")
        if not is_document(sender) or not is_document(msg) or sender.get("is_bot") is not False:
            return
        chat, origin = msg.get("chat"), msg.get("from")
        user = sender.get("id")
        match = re.fullmatch(r"pick/(\d{4}-\d{2}-\d{2}-[0-9a-f]{20})/([1-9]|refresh|view)", str(callback.get("data", "")))
        if (not match or type(user) is not int or not is_document(chat) or chat.get("type") != "private" or chat.get("id") != user
                or not is_document(origin) or origin.get("id") != self.access.bot_id or not isinstance(callback.get("id"), str)):
            return
        reference, index = match.groups()
        try:
            ctl = self.control(user)
            if index == "refresh":
                result = self.refresh_button(ctl, user, msg, reference, string_field(callback, "id"))
            else:
                board = self.db.editorial_ballots.find_one({**reference_filter(reference), "expires": {"$gt": time.time()}})
                result = "本批选题已失效，请查看最新候选。"
                if board and index == "view":
                    project = string_field(board, "project")
                    with membership_access(ctl.actor.principal, project, shared=True):
                        if ProjectWorkers.key(project, ctl.context(project).project) != board["workspace"]:
                            raise PermissionError("Ballot workspace changed")
                        view = batch_view(board, reference)
                        if view and signature(plans(self.db, board)) == board.get("snapshot"):
                            key = f"pitches/{reference}/{user}/view/{digest(callback['id'])}"
                            outcome = self.deliver(key, _pitch_message(view, user))
                            result = "已发送所选批次。" if outcome == "SENT" else "请在私聊查看，未收到可用 /pitches 查询。"
                elif board:
                    result = choose(ctl, string_field(board, "project"), "/pick", reference + " " + index)
        except (PermissionError, ValueError):
            result = "当前无法选择，请核对项目权限和本期状态。"
        try:
            _ = self.bot.call("answerCallbackQuery", {"callback_query_id": callback["id"], "text": result[:190], "show_alert": True})
        except ValueError:
            # The private receipt is queued independently of the short-lived popup.
            return

    def refresh_button(self, ctl: Control, chat: int, msg: Document, reference: str, callback: str) -> str:
        """Keep one private reply per click, even when a new ballot is already ready."""
        source = "refresh/" + digest([self.access.bot_id, chat, reference, callback])
        if self.db.bot_commands.find_one({"_id": source}, {"_id": 1}):
            return "已处理这次换题请求，请查看私聊回执。"
        # If polling stopped after the ballot update, recover the accepted click on replay.
        fields = {"project": 1, "workspace": 1, "series": 1, "refresh_callback": 1}
        board = self.db.editorial_ballots.find_one({"reference": reference}, fields)
        if not board:
            board = self.db.editorial_ballots.find_one(
                {"refresh_callback": source, "refresh_actor": ctl.actor.principal}, fields,
            )
        project = ""
        record: Document = {}
        if board:
            project = string_field(board, "project")
            workspace = ProjectWorkers.key(project, ctl.context(project).project)
            if workspace != board["workspace"]:
                raise PermissionError("Ballot workspace changed")
            record["workspace_key"] = workspace
            if board.get("refresh_callback") == source:
                result = f"{project} · 换一批请求已受理。查看进度 /pitches {board['series']}"
            else:
                result = choose(ctl, project, "/pitches", "refresh " + reference, callback=source)
        else:
            result = "本批选题已失效，未换题。请发 /pitches 查看最新候选。"
        number = msg.get("message_id")
        record.update(
            bot_id=self.access.bot_id, chat=chat, number=number if type(number) is int else 0,
            principal=ctl.actor.principal, project=project, reply_project=project, command="/pitches",
            status="PREPARED", send_after=time.time(),
            reply={"method": "sendMessage", "chat_id": chat, "text": result},
        )
        _ = self.db.bot_commands.update_one({"_id": source}, {"$setOnInsert": record}, upsert=True)
        return result

    def send_refresh_receipt(self) -> None:
        """The button popup is transient. Keep one private receipt for the requester."""
        now = time.time()
        due: Document = {"refresh_notify_at": {"$lte": now}, "expires": {"$gt": now},
                         "state": {"$in": ["queued", "failed"]}}
        board = self.db.editorial_ballots.find_one(due, sort=[("refresh_notify_at", 1)])
        if not board:
            return
        project = string_field(board, "project")
        reference = string_field(board, "refresh_reference")
        guard = {**due, "_id": board["_id"], "refresh_reference": reference, "state": board["state"]}
        retry = False
        for chat, actor in self.access.telegram.items():
            if actor.service or actor.principal != board["refresh_actor"]:
                continue
            with membership_access(actor.principal, project, shared=True):
                try:
                    workspace = ProjectWorkers.key(project, self.control(int(chat)).context(project).project)
                except (PermissionError, ValueError):
                    continue
                current = self.db.editorial_ballots.find_one(guard)
                if not current or current["workspace"] != workspace:
                    break
                text = (f"{project} · {current['day']}\n" + format_board(current)
                        if current["state"] == "failed" else refresh_receipt(current))
                outcome = self.deliver(f"refresh/{reference}/{current['state']}/{chat}",
                                       {"method": "sendMessage", "chat_id": int(chat), "text": text})
                retry = retry or outcome in ("RETRY", "SENDING")
        _ = self.db.editorial_ballots.update_one(guard, {"$set": {"refresh_notify_at": now + 15}}
                                                if retry else {"$unset": {"refresh_notify_at": ""}})

    def send_weekly_pitches(self, *, selection_receipt: bool = False) -> None:
        now = time.time()
        field = "selection_notify_at" if selection_receipt else "notify_at"
        selected = ["selected", "submitted", "selection_failed"]
        pending: Document = {field: {"$lte": now}, "state": {"$in": selected}}
        if not selection_receipt:
            pending.update(state={"$in": ["ready", "failed", *selected]}, expires={"$gt": now})
        board = self.db.editorial_ballots.find_one(pending, sort=[(field, 1)])
        if not board:
            return
        failed = board["state"] == "failed"
        identity = "failure_key" if failed else "reference"
        project, reference = string_field(board, "project"), string_field(board, identity)
        guard = {**pending, "_id": board["_id"], identity: reference}
        if board["state"] == "ready" and signature(plans(self.db, board)) != board["snapshot"]:
            _ = self.db.editorial_ballots.update_one({**guard, "state": "ready"},
                        {"$set": {"state": "queued", "attempts": 0, "next": 0}, "$unset": {"notify_at": ""}})
            return
        retry = False
        event = "pick-receipt" if selection_receipt else "pitch-failure" if failed else "pitches"
        for chat, actor in self.access.telegram.items():
            if actor.service:
                continue
            with membership_access(actor.principal, project, shared=True):
                try:
                    ctl = self.control(int(chat))
                    workspace = ProjectWorkers.key(project, ctl.context(project).project)
                except (PermissionError, ValueError):
                    continue
                if workspace != board["workspace"]:
                    continue
                # Someone may pick while deliveries to the other members are still pending.
                current = self.db.editorial_ballots.find_one(guard if selection_receipt else {**guard, "expires": {"$gt": time.time()}})
                if not current:
                    break
                reply: Document = ({"method": "sendMessage", "chat_id": int(chat), "text": format_pick_receipt(current)}
                                   if selection_receipt else _pitch_message(current, int(chat)))
                outcome = self.deliver(f"{event}/{reference}/{chat}", reply)
                retry = retry or outcome in ("RETRY", "SENDING")
        _ = self.db.editorial_ballots.update_one(guard, {"$set": {field: now + 15}} if retry else {"$unset": {field: ""}})

    def send_backup_alerts(self) -> None:
        for path, text in pending_alerts():
            statuses = [
                self.deliver(f"backup/{path.stem}/{chat}", {"method": "sendMessage", "chat_id": int(chat), "text": text})
                for chat, actor in self.access.telegram.items()
                if actor.admin and not actor.service and chat.isdecimal() and int(chat) > 0
            ]
            if statuses and all(status not in ("RETRY", "SENDING") for status in statuses):
                path.unlink(missing_ok=True)

    def send_schedule_alerts(self) -> None:
        reasons = {"policy_denied": "资料策略拒绝", "budget_denied": "项目额度不足",
                   "submission_refused": "请核对权限、任务和产品设置",
                   "invalid_schedule": "计划配置无效，已暂停", "access_revoked": "执行权限已失效，已暂停"}
        plans = self.db.project_schedules
        for plan in plans.find({"failure_notice.next": {"$lte": time.time()}}).limit(10):
            notice = document(plan["failure_notice"])
            project = string_field(plan, "project_id")
            guard = {"_id": plan["_id"], "instance": plan["instance"], "failure_notice": notice}
            retry = False
            for chat, actor in self.access.telegram.items():
                if actor.service or not chat.isdecimal() or int(chat) <= 0:
                    continue
                if actor.principal != plan["principal_id"] and not (
                    actor.admin and plan.get("shared_caption") and plan.get("final_chat", int(chat)) == int(chat)
                ):
                    continue
                try:
                    with membership_access(actor.principal, project, shared=True):
                        ctl = self.control(int(chat))
                        if ProjectWorkers.key(project, ctl.context(project).project) != plan["workspace"]:
                            continue
                        if not plans.find_one(guard, {"_id": 1}):
                            break
                        reason = reasons.get(str(notice["status"]), "请检查计划设置")
                        status = self.deliver(
                            f"schedule/{plan['instance']}/{notice['day']}/{chat}",
                            {"method":"sendMessage", "chat_id":int(chat),
                             "text":f"项目 {project} 的定时计划 {plan['name']} 未能提交。{reason}。请在控制台核对。"},
                        )
                        retry = retry or status in ("RETRY", "SENDING")
                except PermissionError:
                    continue
                except (EmergencyStop, ResourceBusy, OSError):
                    retry = True
                except ValueError:
                    continue
            _ = plans.update_one(guard, {"$set": {"failure_notice.next": time.time() + 30}}
                                 if retry else {"$unset": {"failure_notice": ""}})

    def send_login_alerts(self) -> None:
        """Use the existing delivery ledger even when a schedule has no Telegram owner."""
        for records, pending in ((self.db.team_requests, True), (self.db.workflow_runs, False)):
            row = records.find_one({"login_alert.next": {"$lte": time.time()}},
                                   {"project_id": 1, "login_alert": 1, "binding.project": 1,
                                    "queue_binding.project": 1, "project": 1}, sort=[("login_alert.next", 1)])
            if row is None:
                continue
            project, run = string_field(row, "project_id"), string_field(row, "_id")
            alert = document(row["login_alert"])
            engine = string_field(alert, "engine")
            guard: Document = {"_id": run, "login_alert.id": alert["id"]}
            waiting: Document = ({"status": "waiting_worker", "admitted": {"$ne": True}} if pending
                                 else {"queue.state": "waiting_worker", "queue.login_engine": engine})
            binding = document(row.get("binding" if pending else "queue_binding", {}))
            workspace = binding.get("project", row.get("project"))
            retry = False
            for chat, actor in self.access.telegram.items():
                if not actor.admin or actor.service or not chat.isdecimal() or int(chat) <= 0:
                    continue
                try:
                    ctl = self.control(int(chat))
                    ctl.admin()
                    if str(ctl.context(project).project) != workspace:
                        continue
                except (ValueError, PermissionError, OSError):
                    continue
                if not records.find_one({**guard, **waiting}, {"_id": 1}):
                    break
                command = {"claude": "claude auth login", "gemini": "agy login --no-browser"}.get(engine, "codex login")
                text = (f"项目 {project} 的 {engine} 登录未能自动恢复，任务已暂停。"
                        + f"请在部署账号下检查登录，必要时执行 {command}，然后在控制台恢复原任务。\n任务 {run}")
                status = self.deliver(f"worker-login/{run}/{alert['id']}/{chat}",
                                      {"method": "sendMessage", "chat_id": int(chat), "text": text})
                retry = retry or status == "RETRY"
            _ = records.update_one(guard, {"$set": {"login_alert.next": time.time() + 10}}
                                   if retry else {"$unset": {"login_alert": ""}})

    @contextmanager
    def studio_recipient(self, row: Document) -> Generator[tuple[int, Desk], None, None]:
        # MongoDB decodes larger Telegram IDs as an int subclass.
        chat = row.get("chat")
        if not isinstance(chat, int) or isinstance(chat, bool) or not 0 < chat < 2**52:
            raise PermissionError("Missing recipient")
        chat = int(chat)
        project = string_field(row, "project_id")
        ctl = self.control(chat)
        with membership_access(ctl.actor.principal, project, shared=True):
            desk = Desk(ctl, project)
            if ctl.actor.principal != row["principal_id"] or not desk.enabled or desk.key != row["workspace"]:
                raise PermissionError("Project access changed")
            yield chat, desk

    def send_studio_progress(self, now: float) -> None:
        if not self.access.bot_id:
            return
        jobs = self.db.studio_jobs
        repairs: Document = {
            "bot": self.access.bot_id, "repair_alert": True, "epoch": epoch(),
            "state": "running", "repair_round": {"$gt": 5}, "withdrawn": {"$ne": True},
        }
        for row in jobs.find(repairs).limit(20):
            try:
                check_running()
                with self.studio_recipient(row) as (chat, desk):
                    key = string_field(row, "_id")
                    guard = {**repairs, "_id": key, "workspace": desk.key,
                             "chat": chat, "principal_id": row["principal_id"]}
                    if not jobs.find_one(guard, {"_id": 1}):
                        continue
                    note = (
                        f"{desk.project} · 分镜返修已超过 5 轮\n"
                        f"第 {row['repair_round']} 轮复审仍未通过。{str(row.get('detail', ''))[:380]}\n"
                        "建议继续等待。无需回复，系统会继续返修和复审。"
                        "返修只修改分镜，不增加拍摄次数。停止后不会继续后续镜头。\n"
                        f"/studio stop {key}"
                    )
                    result = self.deliver(f"studio/{key}/repair", {
                        "method": "sendMessage", "chat_id": chat, "text": note,
                        "link_preview_options": {"is_disabled": True},
                        "reply_markup": {"inline_keyboard": [[
                            {"text": "停止返修", "callback_data": f"film/{key}/stop"}
                        ]]},
                    })
                    if result != "RETRY":
                        _ = jobs.update_one(guard, {"$unset": {"repair_alert": ""}})
            except EmergencyStop:
                return
            except (ValueError, KeyError, PermissionError, ResourceBusy):
                continue
        due: Document = {
            "bot": self.access.bot_id, "epoch": epoch(),
            "stop": {"$ne": True}, "withdrawn": {"$ne": True},
            "$or": [
                {"action": "library", "state": "running", "sequence_id": {"$exists": True},
                 "clips.0": {"$exists": True}},
                {"action": "render", "state": "reviewing", "repair_plan": {"$exists": True},
                 "retake_notice": {"$ne": True}},
                {"action": "render", "state": "reviewing", "start_notice": True,
                 "repair_plan": {"$exists": False}, "review_notice": {"$ne": True}},
                {"action": "render", "state": "rendering", "start_notice": {"$ne": True}},
                {"action": "render", "state": {"$in": WAITING}, "start_notice": True,
                 "download_notice": {"$ne": True}},
                {"action": "render", "state": "rendering", "usage_alert": True, "usage_notice": {"$ne": True}},
                {"action": "render", "state": "rendering", "progress_at": {"$lte": now - PROGRESS_INTERVAL}},
                {"action": "render", "state": "rendering", "start_notice": True,
                 "progress_at": {"$exists": False}, "created": {"$lte": now - PROGRESS_INTERVAL}},
                {"action": "render", "state": {"$in": WAITING}, "created": {"$lte": now - WAIT_INTERVAL},
                 "start_notice": {"$ne": True},
                 "wait_notice_at": {"$not": {"$gt": now - WAIT_INTERVAL}}},
            ],
        }
        for row in jobs.find(due):
            try:
                check_running()
                with self.studio_recipient(row) as (chat, desk):
                    notice = desk.render_notice(row, now)
                    if not notice:
                        continue
                    event, text = notice
                    guard: Document = {**due, "_id": row["_id"], "workspace": desk.key,
                                       "principal_id": row["principal_id"], "chat": chat, "state": row["state"]}
                    if event.startswith("clip/"):
                        guard["clips"] = row["clips"]
                    if event == "review":
                        guard["repair_plan"] = {"$exists": False}
                    if not jobs.find_one(guard, {"_id": 1}):
                        continue
                    result = self.deliver(f"studio/{row['_id']}/{event}",
                                          {"method": "sendMessage", "chat_id": chat, "text": text})
                    if result != "RETRY":
                        fields: Document = {}
                        if event.startswith("clip/"):
                            fields["last_clip_notice"] = event.split("/")[1]
                        elif event.startswith("wait/"):
                            fields["wait_notice_at"] = now
                        elif event in ("review", "retake"):
                            fields[event + "_notice"] = True
                        else:
                            fields["progress_at"] = now
                            if event == "download_recovery":
                                fields.update(download_notice=True, start_notice=False, wait_notice_at=now)
                            elif event == "started/replacement":
                                fields.update(download_notice=True, start_notice=True, replacement_started=True)
                            elif event == "started":
                                fields["start_notice"] = True
                            elif event == "usage":
                                fields["usage_notice"] = True
                        _ = jobs.update_one(guard, {"$set": fields})
            except EmergencyStop:
                return
            except (OSError, ValueError, KeyError, OverflowError, RecursionError):
                # Missing or partially written metering data can be read on the next poll.
                continue

    def pending_film(self, ctl: Control, chat: int, key: str) -> Desk:
        check_running()
        # Both callers have verified the Telegram message. Resolve its original
        # workspace under today's access policy without changing chat preferences.
        row = self.db.studio_jobs.find_one(
            {"_id": key, "bot": self.access.bot_id, "chat": chat,
             "principal_id": ctl.actor.principal}
        )
        if not row:
            raise PermissionError("Unknown film")
        desk = Desk(ctl, string_field(row, "project_id"))
        if (
            not desk.library
            or not desk.can_render
            or row.get("workspace") != desk.key
            or row.get("withdrawn")
        ):
            raise PermissionError("Film unavailable")
        decision = row.get("manual_review")
        if is_document(decision):
            if decision.get("outcome") == "approve":
                if row["state"] == "done":
                    raise FilmNotice("本版已通过验收并归档，无需重复操作。")
                raise FilmNotice("本版已通过验收，归档尚未完成，无需重复操作。")
            if decision.get("outcome") == "revise":
                raise FilmNotice("本版已记录修改意见，未自动重拍。")
            raise FilmNotice("本版验收已结束，待验收副本已保留。")
        if (
            row.get("epoch") != epoch()
            or decision is not None
            or row.get("state") != "inspect"
            or not row.get("acceptance")
            or not row.get("preview_ready")
            or not row.get("review_hash")
        ):
            raise FilmNotice("本版当前不可验收，请查看制作台的最新状态。")
        return desk

    @staticmethod
    def recovery_seal(group: Document) -> str:
        return digest(
            [
                group.get(field)
                for field in (
                    "_id",
                    "active",
                    "clips",
                    "resume_id",
                    "sequence_id",
                    "shot_seal",
                    "binding",
                    "workspace",
                    "principal_id",
                    "epoch",
                )
            ]
        )

    def recovery_retry(self, desk: Desk, key: str, anchor: str) -> str:
        # Only a fresh card after a rejected check can issue a new request.
        rejected = self.db.studio_jobs.find_one(
            {
                **desk.scope,
                "principal_id": desk.ctl.actor.principal,
                "action": "library",
                "state": "failed",
                "bot": self.access.bot_id,
                "args": {"$regex": f"^recover {key} {anchor} "},
            },
            {"_id": 1},
            sort=[("created", -1)],
        )
        return string_field(rejected, "_id") if rejected else ""

    def recovery_card(
        self, desk: Desk, row: Document, chat: int, reply: Document
    ) -> None:
        if (
            row.get("state") != "inspect"
            or row.get("action") != "library"
            or not row.get("sequence_id")
            or row.get("acceptance")
            or row.get("stop")
            or row.get("withdrawn")
            or row.get("epoch") != epoch()
            or row.get("bot") != self.access.bot_id
            or row.get("chat") != chat
            or row["principal_id"] != desk.ctl.actor.principal
            or not desk.can_render
            or not desk.library
        ):
            return
        try:
            progress = desk.group_progress(row)
            anchor = string_field(row, "active")
            original = desk.find(anchor)
            child = (
                desk.find(string_field(original, "replacement"))
                if original.get("replacement")
                else original
            )
            if (
                not progress
                or child["principal_id"] != row["principal_id"]
                or child["state"] not in ("failed", "cancelled")
            ):
                return
            seq = desk.find(string_field(row, "sequence_id"))
            clips, shots = row["clips"], seq["shot_briefs"]
            if not is_string_list(clips) or not is_string_list(shots):
                return
            left = len(shots) - len(clips)
        except (ValueError, KeyError, PermissionError):
            return
        key = string_field(row, "_id")
        actions = [("继续制作（计费）", "resume"), ("修改后继续", "amend"), ("放弃制作", "abandon")]
        index = len(clips) + 1
        stage = {"plan": "分镜与预审", "render": "拍摄", "library": "后期"}.get(
            str(child.get("action")), "制作"
        )
        episode = seq.get("episode")
        pitch = episode.get("pitch") if is_document(episode) else None
        title = pitch.get("title") if is_document(pitch) else None
        name = f"《{title}》" if isinstance(title, str) and title.isprintable() and 0 < len(title) <= 100 else ""
        lines = [f"{desk.project} · {name}整组已停止 · {key}", progress + "未自动重拍。"]
        detail = str(child.get("detail") or row.get("text") or "").strip()
        if child.get("creative_decision"):
            # The standalone planning prompt does not apply to a paid group.
            detail = detail.partition("请回复本消息")[0].strip()
            fix = str(child.get("suggested_fix") or "").strip()
            if fix and fix not in detail:
                detail += f"\n建议修改为 {fix[:360]}"
        if not detail:
            detail = "尚未确认中断原因，请先核对记录，暂缓重试。"
        lines.append(f"{stage}中断 · {detail[:760]}")
        if not left:
            # A post-production incident is not a new shooting decision.
            lines.extend([
                "无需重新开拍或选择剪辑。请由维护者核对中断记录，从故障阶段恢复。",
                f"中断记录 /studio show {child['_id']}",
            ])
            reply.update(_command_reply({"chat_id": chat}, "/studio", "\n".join(lines)))
            reply["link_preview_options"] = {"is_disabled": True}
            return
        preview = seq.get("rehearsal")
        if (row.get("approved_board") and row["approved_board"] == seq.get("board_seal")
                and not seq.get("withdrawn") and is_document(preview)):
            file_id = preview.get("id")
            if isinstance(file_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", file_id):
                lines.append(f"原定预演 https://drive.google.com/file/d/{file_id}/view")
        lines.extend([
            f"继续制作 · 保留已保存镜头，重新规划并预审第 {index} 镜。剩余 {left} 镜，获配后计费，本镜可能从头生成。",
            f"修改后继续 · 只修改第 {index} 镜，提交意见后另行确认计费。",
            "每镜独立退修最多补拍一次，已用次数保留。补拍和断点续算另计费。",
        ])
        lines.extend(["放弃制作 · 结束本组，保留原文件。", f"中断记录 /studio show {child['_id']}"])
        reply.update(_command_reply({"chat_id": chat}, "/studio", "\n".join(lines)))
        reply["link_preview_options"] = {"is_disabled": True}
        reply["_recovery"] = {
            "key": key,
            "active": anchor,
            "seal": self.recovery_seal(row),
            "retry": self.recovery_retry(desk, key, anchor),
            "actions": [code for _, code in actions],
        }
        reply["reply_markup"] = {
            "inline_keyboard": [
                [
                    {"text": label, "callback_data": f"film/{key}/{code}"}
                    for label, code in actions
                ]
            ]
        }

    def stopped_group(self, chat: int, key: str, anchor: str) -> tuple[Desk, Document]:
        check_running()
        ctl = self.control(chat)
        group = self.db.studio_jobs.find_one(
            {
                "_id": key,
                "chat": chat,
                "bot": self.access.bot_id,
                "principal_id": ctl.actor.principal,
                "state": "inspect",
                "active": anchor,
                "epoch": epoch(),
                "stop": {"$ne": True},
                "withdrawn": {"$ne": True},
                "sequence_id": {"$exists": True},
            }
        )
        if not group or group.get("acceptance"):
            raise FilmNotice("本次停止已处理或状态已变化，请查看最新制作进度。")
        desk = Desk(ctl, string_field(group, "project_id"))
        if not desk.library or not desk.can_render or group["workspace"] != desk.key:
            raise PermissionError("Project changed")
        return desk, group

    def group_decision(self, chat: int, number: int, key: str, choice: str) -> str:
        sent = self.db.bot_deliveries.find_one(
            {
                "_id": {"$regex": f"^{self.access.bot_id}/"},
                "chat_id": chat,
                "message_id": number,
                "status": "SENT",
                "recovery.key": key,
                "recovery.actions": choice,
            }
        )
        if not sent:
            raise FilmNotice("请使用原私聊中的最新停止卡片。")
        card = document(sent["recovery"])
        anchor = string_field(card, "active")
        desk, group = self.stopped_group(chat, key, anchor)
        if self.recovery_seal(group) != card.get("seal"):
            raise FilmNotice("镜头或交付设置已变化，请重新查看整组进度。")
        if choice == "amend":
            status = self.deliver(
                f"studio/{key}/amend/{anchor}/{number}",
                {
                    "method": "sendMessage",
                    "chat_id": chat,
                    "reply_parameters": {"message_id": number},
                    "text": f"请回复此消息，说明 {desk.project} 本次中断镜头要怎么改（1–500 字）。其他镜头保持原样，确认计费后才继续。回复「取消」退出。",
                    "reply_markup": {"force_reply": True},
                },
            )
            return "请回复修改意见。" if status == "SENT" else "未能送达，请稍后再试。"
        decision = "abandon" if choice == "abandon" else "CONFIRM"
        if choice == "apply":
            decision += " " + string_field(card, "note")
        retry = string_field(card, "retry")
        if retry and not re.fullmatch("[a-f0-9]{16}", retry):
            raise FilmNotice("请重新查看整组进度。")
        order = desk.submit(
            f"library recover {key} {anchor} "
            + (f"retry {retry} " if retry else "")
            + decision,
            f"recover/{key}/{anchor}" + (f"/{retry}" if retry else ""),
            chat=chat,
            bot=self.access.bot_id,
        )
        if order["state"] == "failed":
            return str(order.get("detail", "请检查制作记录。"))[:170]
        return "已收到请求，正在核对原组记录。"

    def look_button(self, key: str, choice: str, chat: int, number: int, token: str) -> str:
        check_running()
        if not self.db.bot_deliveries.find_one({
            "chat_id": chat, "message_id": number, "status": "SENT",
            "$or": [{"_id": self.delivery_id(f"studio/{key}")},
                    {"board.offer.shoot": key, "board.bot_id": self.access.bot_id}],
        }, {"_id": 1}):
            raise FilmNotice("请使用原私聊中的定妆或预演卡。")
        item = self.db.studio_jobs.find_one({
            "_id": key, "chat": chat, "bot": self.access.bot_id, "epoch": epoch(),
        })
        if not item:
            raise FilmNotice("请使用当前制作方案。")
        with self.studio_recipient(item) as (_, desk):
            _ = desk.current_look(key)
            if choice in ("lookedit", "lookmotion"):
                style = choice == "lookedit"
                prompt = ("请回复这条消息，说明造型如何修改，例如「更拟人，保留白毛和长耳」。只出方案，修图需另行确认计费。"
                          if style else "请回复这条消息，说明动作、场景或镜头如何调整。沿用定妆图，重新预演，不开拍。")
                status = self.deliver(f"studio/{key}/{choice}/{token}", {
                    "method": "sendMessage", "chat_id": chat, "reply_parameters": {"message_id": number},
                    "text": prompt + "回复「取消」保留当前版本。",
                    "reply_markup": {"force_reply": True},
                })
                return "请回复修改意见。" if status == "SENT" else "未能送达，请稍后再试。"
            operation = choice[4:].replace("use-", "use ", 1)
            result = desk.submit(f"look {key} {operation}", f"look/{key}/{choice}",
                                 chat=chat, bot=self.access.bot_id)
            adopted = f"{choice[-1]} 号定妆图" if choice.startswith("lookuse-") else "定妆图"
            text = ("已放弃本版，保留已交付文件。" if choice == "lookdrop" else
                    f"已采用{adopted}，预演已排队，未开拍。查看进度 /studio show {result['_id']}")
        _ = self.deliver(f"studio/{key}/decision", {
            "method": "sendMessage", "chat_id": chat, "reply_parameters": {"message_id": number},
            "text": text,
        })
        return text

    def film_button(self, callback: Document) -> None:
        sender, msg = callback.get("from"), callback.get("message")
        match = re.fullmatch(
            r"film/([a-f0-9]{16})/(approve|edit|drop|stop|replan|resume|amend|abandon|apply|lookuse(?:-[123])?|lookedit|lookmotion|lookdrop|retry-[a-f0-9]{16})", str(callback.get("data", ""))
        )
        if (
            not match
            or not is_document(sender)
            or not is_document(msg)
            or not isinstance(callback.get("id"), str)
        ):
            return
        chat, number = sender.get("id"), msg.get("message_id")
        room, origin = msg.get("chat"), msg.get("from")
        if (
            type(chat) is not int
            or type(number) is not int
            or sender.get("is_bot") is not False
            or not is_document(room)
            or room.get("type") != "private"
            or room.get("id") != chat
            or not is_document(origin)
            or origin.get("id") != self.access.bot_id
        ):
            return
        key, choice = match.groups()
        event = f"studio/{key}"
        if choice != "replan":
            event += "/repair" if choice == "stop" else "/acceptance"
        try:
            if choice.startswith("retry-"):
                token = choice[6:]
                check_running()
                if not self.db.bot_deliveries.find_one({
                    "_id": self.delivery_id(f"studio/{key}/retry/{token}"), "chat_id": chat,
                    "message_id": number, "status": "SENT",
                }):
                    raise FilmNotice("请使用原私聊中的最新恢复卡。")
                item = self.db.studio_jobs.find_one({"_id": key, "retry_token": token, "chat": chat,
                                                      "bot": self.access.bot_id, "epoch": epoch()})
                if not item:
                    raise FilmNotice("本次中断已经处理，请查看最新进度。")
                with self.studio_recipient(item) as (_, desk):
                    _ = desk.submit(f"retry {key} {token}", f"retry/{key}/{token}", chat=chat, bot=self.access.bot_id)
                raise FilmNotice(safe_retry(item) + "已受理，不重新出图或拍摄。")
            if choice.startswith("look"):
                raise FilmNotice(self.look_button(key, choice, chat, number, str(callback["id"])))
            if choice in ("resume","amend","abandon","apply"):
                raise FilmNotice(self.group_decision(chat, number, key, choice))
            if not self.db.bot_deliveries.find_one(
                {
                    "_id": self.delivery_id(event),
                    "chat_id": chat,
                    "message_id": number,
                    "status": "SENT",
                }
            ):
                raise FilmNotice("无法核实这条消息，请使用原私聊中的最新操作卡。")
            if choice == "replan":
                check_running()
                original = self.db.studio_jobs.find_one({
                    "_id": key, "chat": chat, "bot": self.access.bot_id, "epoch": epoch(),
                    "withdrawn": {"$ne": True}, "state": "failed",
                })
                if not original or not (command := _creative_plan(original)):
                    raise FilmNotice("原分镜已不可用，请查看最新记录。")
                with self.studio_recipient(original) as (_, source):
                    revised = source.submit(command, f"replan/{key}", chat=chat, bot=self.access.bot_id)
                    new_id = string_field(revised, "_id")
                _ = self.deliver(f"studio/{key}/replanned", {
                    "method": "sendMessage", "chat_id": chat, "reply_parameters": {"message_id": number},
                    "text": f"已提交分镜规划，未开拍。查看进度 /studio show {new_id}",
                })
                raise FilmNotice("已提交重新规划，无需重复点击。")
            if choice == "stop":
                check_running()
                item = self.db.studio_jobs.find_one({
                    "_id": key, "chat": chat, "bot": self.access.bot_id,
                    "repair_round": {"$gt": 5}, "epoch": epoch(), "withdrawn": {"$ne": True},
                })
                if not item:
                    raise FilmNotice("此返修已失效，请查看制作台。")
                with self.studio_recipient(item) as (_, target):
                    ended = target.submit("stop " + key, f"stop-repair/{key}")
                if ended["state"] == "cancelled":
                    raise FilmNotice("返修已停止。")
                raise FilmNotice("这轮返修已经结束，请查看最新分镜状态。")
            desk = self.pending_film(self.control(chat), chat, key)
            if choice == "edit":
                status = self.deliver(
                    f"studio/{key}/feedback/{callback['id']}",
                    {
                        "method": "sendMessage",
                        "chat_id": chat,
                        "reply_parameters": {"message_id": number},
                        "text": f"请回复此消息，写下对 {desk.project} · {key} 的修改意见（1–500 字）。提交后本版结束，保留 Drive 副本，不自动重拍。回复「取消」可退出。",
                        "reply_markup": {"force_reply": True},
                    },
                )
                notice = (
                    "请回复修改意见。" if status == "SENT" else "未能送达，请稍后再试。"
                )
            else:
                operation = (
                    f"approve {key} CONFIRM"
                    if choice == "approve"
                    else f"reject {key} 放弃本版"
                )
                _ = desk.submit(
                    "library " + operation,
                    f"disposition/{key}/{number}",
                    chat=chat,
                    bot=self.access.bot_id,
                )
                notice = (
                    "已提交验收，等待归档回执。"
                    if choice == "approve"
                    else "已提交放弃请求，保留待验收副本。"
                )
        except (FilmNotice, StudioError) as exc:
            notice = str(exc)
        except PermissionError:
            notice = "无法访问原项目或影片，请核对账号和项目权限。"
        except (ResourceBusy, EmergencyStop):
            notice = "制作台暂不可用，请稍后重试。"
        except ProjectLimitReached:
            notice = "原项目已达到限额，请联系项目管理员。"
        except (ValueError, KeyError):
            notice = "未能提交，请查看原项目的制作记录。"
        with suppress(ValueError):
            _ = self.bot.call(
                "answerCallbackQuery",
                {"callback_query_id": callback["id"], "text": notice},
            )

    def film_feedback(
        self, ctl: Control, chat: int, number: int, msg: Document, text: str
    ) -> bool:
        quote = msg.get("reply_to_message")
        if (
            not is_document(quote)
            or not is_document(sender := quote.get("from"))
            or sender.get("id") != self.access.bot_id
            or type(quote.get("message_id")) is not int
        ):
            return False
        prompt = self.db.bot_deliveries.find_one(
            {
                "chat_id": chat,
                "message_id": quote["message_id"],
                "status": "SENT",
                "_id": {
                    "$regex": f"^{self.access.bot_id}/studio/[a-f0-9]{{16}}/(feedback|amend|lookedit|lookmotion)/"
                },
            },
            {"_id": 1},
        )
        if not prompt:
            return False
        parts = string_field(prompt, "_id").split("/")
        key = parts[2]
        editing = parts[3] == "amend"
        look = parts[3] in ("lookedit", "lookmotion")
        reason = text.strip()
        try:
            if look and reason in ("取消", "/cancel"):
                result = "已退出修改，保留当前版本。"
            elif reason in ("取消", "/cancel"):
                result = (
                    "已退出修改，原组保持停止。"
                    if editing
                    else "已退出修改，原片仍待验收。"
                )
            elif len(reason) > 500 or reason.startswith("/"):
                result = "请回复 1–500 字的修改意见，或回复「取消」。"
            elif look:
                check_running()
                item = self.db.studio_jobs.find_one({
                    "_id": key, "chat": chat, "bot": self.access.bot_id, "epoch": epoch(),
                })
                if not item:
                    raise FilmNotice("这版已失效。")
                with self.studio_recipient(item) as (_, desk):
                    changed = desk.submit(f"look {key} {parts[3][4:]} {reason}",
                                          f"tg/{self.access.bot_id}/{chat}/{number}",
                                          chat=chat, bot=self.access.bot_id)
                result = f"修改已受理，未启动计费制作。查看进度 /studio show {changed['_id']}"
            elif editing:
                anchor = parts[4]
                desk, group = self.stopped_group(chat, key, anchor)
                _ = self.deliver(
                    f"studio/{key}/apply/{anchor}/{number}",
                    {
                        "chat_id": chat,
                        "method": "sendMessage",
                        "reply_parameters": {"message_id": number},
                        "text": f"{desk.project} · {key}\n{desk.group_progress(group)}\n仅修改中断镜头：{reason}\n预审通过后继续剩余镜头。获配后计费，补拍和断点续算另计费。不点击则保持停止。",
                        "reply_markup": {
                            "inline_keyboard": [
                                [
                                    {
                                        "text": "确认修改并继续（计费）",
                                        "callback_data": f"film/{key}/apply",
                                    }
                                ]
                            ]
                        },
                        "_recovery": {
                            "key": key,
                            "active": anchor,
                            "seal": self.recovery_seal(group),
                            "retry": self.recovery_retry(desk, key, anchor),
                            "actions": ["apply"],
                            "note": reason,
                        },
                        "link_preview_options": {"is_disabled": True},
                    },
                )
                return True
            else:
                desk = self.pending_film(ctl, chat, key)
                _ = desk.submit(
                    f"library revise {key} {reason}",
                    f"feedback/{key}/{number}",
                    chat=chat,
                    bot=self.access.bot_id,
                )
                result = f"已提交 {key} 的修改意见，等待处理。未安排重拍。"
        except (FilmNotice, StudioError) as exc:
            result = str(exc)
        except PermissionError:
            result = "无法访问原项目或影片，请核对账号和项目权限。"
        except (ValueError, KeyError, ProjectLimitReached, EmergencyStop):
            result = "未能记录修改意见，请查看原项目的制作记录。"
        _ = self.deliver(
            f"feedback/{chat}/{number}",
            {
                "chat_id": chat,
                "method": "sendMessage",
                "text": result,
                "reply_parameters": {"message_id": number},
            },
        )
        return True

    def board_confirmation(
        self, desk: Desk, job: Document, chat: int
    ) -> tuple[Document, Document] | None:
        if not self.conversational or job["state"] != "done" or not desk.can_render or job.get("look_next"):
            return None
        preparing = bool(job.get("preparation_for") and dialogue.image_plan(job))
        if job.get("shot_briefs") and job["action"] == "library" and desk.library:
            operation = "library produce"
        elif job.get("plan_hash") and job["action"] in (
            "plan",
            "first",
            "reference",
            "remix",
        ):
            if dialogue.image_plan(job) and not preparing:
                return None
            operation = "render"
        else:
            return None
        key = string_field(job, "_id")
        board: Document = {
            "_id": f"studio/{key}",
            "chat": chat,
            "bot_id": self.access.bot_id,
            "project": desk.project,
            "workspace_key": desk.key,
            "principal": job["principal_id"],
            "dialog_epoch": job.get("epoch"),
        }
        intent = dialogue.Intent(action="studio", args=f"{operation} {key}")
        try:
            question, seal = dialogue.review(desk.ctl, board, intent, board=job)
        except (KeyError, PermissionError, ValueError):
            return None
        if not question:
            return None
        content = (
            str(job.get("text", ""))
            .rstrip()
            .replace(f"/studio {operation} {key} CONFIRM", "")
            .strip()
        )
        body = "\n".join(
            filter(
                None,
                (
                    f"{desk.project} · 定妆方案 · {key}" if preparing else f"{desk.project} · 分镜已就绪，尚未开拍 · {key}",
                    dialogue.production_charge(job),
                    "本卡只确认出图，视频须另行确认。请在原项目使用。" if preparing else _SHOOT_VALIDITY,
                    str(job.get("detail", "")),
                    content,
                ),
            )
        )
        reply = _command_reply({"chat_id": chat}, "/studio", body)
        if reply["method"] == "sendMessage":
            reply["link_preview_options"] = {"is_disabled": True}
        board["offer"] = _confirmation(
            reply, intent, question, seal, "确认定妆（计费）" if preparing else "确认开拍（计费）", shoot=key
        )
        if preparing or job.get("look_from"):
            self.look_controls(reply, key, document(board["offer"]), preview=not preparing,
                               correction=bool(job.get("still_retry")))
        return reply, board

    @staticmethod
    def look_controls(reply: Document, key: str, offer: Document | None = None, *, preview: bool = False,
                      correction: bool = False, failed: bool = False, numbers: list[str] | None = None) -> None:
        def button(label: str, code: str) -> Document:
            return {"text": label, "callback_data": f"film/{key}/look{code}"}

        actions = [button("修改要求" if correction else "修改造型", "edit")]
        if preview:
            actions.append(button("修改动作或场景", "motion"))
        actions.append(button("放弃", "drop"))
        primary = ({"text": "确认开拍（计费）" if preview else ("按建议重做（计费）" if correction else "确认定妆（计费）"),
                    "callback_data": f"talk/{offer['token']}/ok"} if offer
                   else button("采用并预演", "use"))
        adoption = [primary]
        if not offer and numbers and len(numbers) > 1:
            adoption = [button(f"采用 {n} 号", "use-" + n) for n in numbers]
        reply["reply_markup"] = {"inline_keyboard": [actions] if failed else [adoption, actions]}
        if reply["method"] == "sendMessage":
            reply["link_preview_options"] = {"is_disabled": True}

    def send_studio_results(self) -> None:
        for row in self.db.studio_jobs.find(
            {"bot": self.access.bot_id, "notify": True, "notify_after": {"$not": {"$gt": time.time()}}}
        ).limit(20):
            try:
                with self.studio_recipient(row) as (chat, desk):
                    key = string_field(row, "_id")
                    event = f"studio/{key}"
                    if row.get("resume_id"):
                        event += "/" + string_field(row, "resume_id")
                    if row.get("gpu_quarantine"):
                        event += "/quarantine"
                    board = None
                    fallback: Document = {"method":"sendMessage","chat_id":chat,
                                          "text":f"制作结果卡片无法显示，请查看 /studio show {key} 。无需重复开拍。"}
                    if int(str(row.get("notify_failures", 0))) >= 3:
                        status = self.deliver(event + "/plain", fallback)
                        if status in ("RETRY","SENDING"):
                            continue
                        _ = self.db.studio_jobs.update_one({"_id":key,"state":row["state"],"retry_token":row.get("retry_token")},
                            {"$set":{"notify_status":status},"$unset":{"notify":"","notify_after":"","notify_failures":""}})
                        continue
                    reply: Document = _command_reply(
                        {"chat_id": chat}, "/studio", receipt(row)
                    )
                    if row.get("director_answer") and not row.get("master") and row["state"] == "done":
                        reply = _command_reply({"chat_id": chat}, "/studio", f"{row['detail']}\n{row['director_answer']}")
                        reply["link_preview_options"] = {"is_disabled": True}
                    if row.get("kind") == "look_review" and row["state"] == "done" and not row.get("look_next"):
                        self.look_controls(reply, key, numbers=look_numbers(row))
                    if card := self.board_confirmation(desk, row, chat):
                        reply, board = card
                    if label := safe_retry(row):
                        token = string_field(row, "retry_token")
                        event = f"studio/{key}/retry/{token}"
                        reply["reply_markup"] = {"inline_keyboard": [[{
                            "text": label + "（不重拍）", "callback_data": f"film/{key}/retry-{token}",
                        }]]}
                    elif failed_look(row):
                        self.look_controls(reply, key, preview=bool(row.get("look_from")), failed=True)
                    elif row["state"] in ("inspect", "failed") and not row.get("acceptance"):
                        body = receipt(row)
                        progress = ""
                        if row.get("sequence_id"):
                            with suppress(ValueError, PermissionError, KeyError):
                                progress = desk.group_progress(row)
                        if progress:
                            body += (f"\n{progress}\n停止后未自动重拍。请先核对失败原因，"
                                     "不要重复提交整组。")
                        elif not row.get("creative_decision"):
                            body += (f"\n建议先查看记录 /studio show {key}，核对原因后回复这条消息说明要调整的地方。"
                                     "如涉及计费，请先核对已有结果，避免重复开拍。")
                        reply = _command_reply({"chat_id": chat}, "/studio", body)
                        self.recovery_card(desk, row, chat, reply)
                    if _creative_plan(row):
                        reply["reply_markup"] = {"inline_keyboard": [[{
                            "text": "按建议重新规划" if row.get("creative_decision") else "按原要求重新规划（不开拍）",
                            "callback_data": f"film/{key}/replan",
                        }]]}
                    if (
                        row.get("acceptance")
                        and not safe_retry(row)
                        and row["state"] == "inspect"
                        and row.get("preview_ready")
                        and not row.get("manual_review")
                    ):
                        event += "/acceptance"
                        reply = {
                            "chat_id": chat,
                            "method": "sendMessage",
                            "text": receipt(row)[:1900] + (
                                "\n\n想保留本版再讨论或试剪，请切到本项目后直接回复这条消息。选择「提出修改」并提交意见会结束本版。"
                                if desk.profile.get("director_chat") is True else ""
                            ),
                            "link_preview_options": {"is_disabled": True},
                            "reply_markup": {
                                "inline_keyboard": [
                                    [
                                        {
                                            "text": label,
                                            "callback_data": f"film/{key}/{action}",
                                        }
                                        for label, action in (
                                            ("通过验收", "approve"),
                                            ("提出修改", "edit"),
                                            ("放弃", "drop"),
                                        )
                                    ]
                                ]
                            },
                        }
                    status = self.deliver(event, reply, board=board)
                    if status == "REFUSED":
                        # The server explicitly declined the card. An uncertain send is never replayed.
                        status = self.deliver(event + "/plain", fallback)
                    if status in ("RETRY", "SENDING"):
                        continue
            except PermissionError:
                status = "MEMBERSHIP_REVOKED"
            except (EmergencyStop, ResourceBusy):
                continue
            except (ValueError, KeyError, TypeError, OSError):
                failures = min(6, int(str(row.get("notify_failures", 0))) + 1)
                _ = self.db.studio_jobs.update_one(
                    {"_id": row["_id"], "state": row["state"], "retry_token": row.get("retry_token")},
                    {"$set": {"notify_failures": failures, "notify_after": time.time() + 5 * 2**failures}},
                )
                continue
            _ = self.db.studio_jobs.update_one(
                {"_id": row["_id"], "state": row["state"], "retry_token": row.get("retry_token")},
                {"$set":{"notify_status":status},"$unset": {"notify": "", "notify_after":"", "notify_failures":""}}
            )

    def intervention_notice(self, run: str, status: Document) -> str | None:
        """Allow a final-only watcher to report actionable stops, never transient planning."""
        state = str(status.get("status"))
        if state == "paused" and ("research_gap" in status or "skill_error" in status):
            return readable("/status", status)
        if state not in ("waiting_worker", "waiting_master", "waiting_budget", "waiting_policy", "paused"):
            return None
        if "login_engine" in status:
            return None
        if "scheduler" not in status and not self.db.team_requests.find_one({
            "_id": run, "admitted": {"$ne": True}, "status": state,
            "planning.state": {"$in": ["finished", "failed"]}, "login_engine": {"$exists": False},
        }, {"_id": 1}):
            return None
        return intervention(state, run)

    def waiting_notice(self, row: Document, kind: str, *, immediate: bool = False) -> bool:
        """Keep the watcher open. Stable notice fingerprints suppress duplicate alerts."""
        now = time.time()
        since = float(str(row["wait_since"])) if row.get("wait_kind") == kind and "wait_since" in row else now
        alert = immediate or now - since >= 900
        _ = self.db.bot_jobs.update_one({"_id":row["_id"], "done":{"$ne":True}}, {"$set":{
            "wait_kind":kind,"wait_since":since,"next_check":now + (60 if alert else 5)}})
        return alert

    def refresh(self) -> None:
        if self.supervisor:
            self.supervisor.flush(self.deliver)
        self.send_replies()
        self.send_studio_results()
        self.send_studio_progress(time.time())
        self.send_backup_alerts()
        self.send_login_alerts()
        self.send_schedule_alerts()
        self.send_refresh_receipt()
        self.send_weekly_pitches()
        self.send_weekly_pitches(selection_receipt=True)
        for row in self.db.bot_jobs.find(
            {"bot_id": self.access.bot_id, "done": {"$in": [False, None]},
             "$or": [{"next_check": {"$exists": False}}, {"next_check": {"$lte": time.time()}}]}
        ):
            chat = TypeAdapter(int).validate_python(row["chat"])
            req = string_field(row, "_id")
            project = string_field(row, "project")
            address: Document = {
                "chat_id": chat,
                **({"reply_parameters": {"message_id": row["number"]}} if "number" in row else {}),
            }
            first = f"{self.access.bot_id}/{chat}/{row.get('number')}"
            quiet = row.get("final_only") is True
            watched = str(row.get("watched_request", req))
            sent = {"status": "SENT"} if quiet else self.db.bot_deliveries.find_one({"_id": self.delivery_id(first)})
            if not sent or sent["status"] in ("SENDING", "RETRY"):
                continue
            if sent["status"] != "SENT":
                state = "INITIAL_DELIVERY_REFUSED" if sent["status"] == "REFUSED" else "RECONCILE_INITIAL_DELIVERY"
                _ = self.db.bot_jobs.update_one(
                    {"_id": req}, {"$set": {"done": True, "delivery_status": state}}
                )
                continue
            terminal = False
            waiting = False
            verification_pending = False
            try:
                ctl = self.control(chat)
                if row.get("principal", ctl.actor.principal) != ctl.actor.principal:
                    raise PermissionError("Chat identity changed")
                owner = self.final_job_owner(row, ctl, chat)
                ctx = owner.context(project, watched)
                workspace_key = ProjectWorkers.key(project, ctx.project)
                if row.get("workspace_key", workspace_key) != workspace_key:
                    raise PermissionError("Project workspace changed")
            except PermissionError:
                _ = self.db.bot_jobs.update_one(
                    {"_id": req}, {"$set": {"done": True, "delivery_status": "MEMBERSHIP_REVOKED"}}
                )
                continue
            try:
                terminal = self.db.workflow_runs.find_one(
                    {"_id": ctx.run_id, "queue.state": "done"}, {"_id": 1}
                ) is not None
                final_result = False
                if row.get("kind") == "team":
                    blocker = None
                    pending: Document = {}
                    if quiet and not terminal:
                        pending = owner.team(project, watched).status()
                        blocker = self.intervention_notice(ctx.run_id, pending)
                        if not blocker and self.db.team_requests.find_one(
                            {"_id":ctx.run_id,"planning.state":"queued","planning.waiting_for":"browser"}, {"_id":1}
                        ):
                            if not self.waiting_notice(row,"browser"):
                                continue
                            waiting = True
                            blocker = f"浏览器已等待 15 分钟，系统会继续申请。请检查占用。\n任务 {ctx.run_id}"
                        if not blocker and pending.get("status") not in ("waiting_site", "cancelled", "needs_reconciliation"):
                            _ = self.db.bot_jobs.update_one({"_id": req}, {"$set": {"next_check": time.time() + 3}})
                            continue
                    # Avoid rebuilding and validating large attachments during a delayed upload.
                    transfer_row = self.db.workflow_runs.find_one({
                        "_id":ctx.run_id,"queue.outcome":{"$in":["completed","changes_required"]},
                        "drive_delivery.state":{"$in":["pending","retry","needs_authorization","needs_permission"]},
                    }, {"drive_delivery.state":1, "queue.outcome":1, "drive_delivery.archive_rejected":1}) if terminal else None
                    if transfer_row and (document(transfer_row["queue"])["outcome"] == "completed"
                                         or document(transfer_row["drive_delivery"]).get("archive_rejected")):
                        report: Document = {"status":"completed","google_drive":transfer_row["drive_delivery"]}
                    else:
                        report = pending if blocker else owner.team(project, watched).result()
                    if (is_document(transfer := report.get("google_drive")) and report.get("status") in ("completed","changes_required")
                            and transfer.get("state") in ("pending","retry","needs_authorization","needs_permission")):
                        waiting = True
                        terminal = False
                        if not self.waiting_notice(row, "drive", immediate=transfer.get("state") in ("needs_authorization","needs_permission")):
                            continue
                        blocker = drive_problem(transfer) + f"\n任务 {ctx.run_id}"
                    terminal = terminal or report.get("status") == "cancelled"
                    if blocker:
                        reply = {**address, "method": "sendMessage",
                                 "text": f"项目 {project} 的任务未交付。\n{blocker}"}
                    elif report.get("status") == "completed":
                        final_result = True
                        terminal = True
                        reply = _command_reply(address, "/result", report, raw=row.get("raw_reply") is True,
                                               as_document=row.get("raw_reply") is True, run=ctx.run_id)
                    elif report.get("status") == "polish_failed":
                        terminal = final_result = True
                        reply = _command_reply(address, "/result", report, raw=row.get("raw_reply") is True, run=ctx.run_id)
                    elif report.get("status") == "changes_required" and report.get("mode") == "editorial":
                        drive = report.get("google_drive")
                        archiving = is_document(drive) and drive.get("review_status") == "rejected" and drive.get("state") in ("pending", "retry")
                        terminal = final_result = not archiving
                        if archiving:
                            reply = {**address, "method": "sendMessage",
                                     "text": f"审核失败，正在归档最终退稿。查看原因：/result {ctx.run_id}"}
                        else:
                            reply = _command_reply(address, "/result", report, raw=row.get("raw_reply") is True, run=ctx.run_id)
                    elif report.get("status") == "waiting_site":
                        site = document(report["site"])
                        snapshot = document(site["snapshot"])
                        if quiet and site["status"] == "APPROVED":
                            continue
                        if site["status"] == "APPROVED":
                            notice = f"项目 {project} 已批准访问 {snapshot['origin']}，正在等待浏览器恢复任务。"
                        else:
                            notice = "\n".join((
                                f"项目 {project} 的 Worker 申请访问 {snapshot['origin']}。批准后此项目的浏览器可再次访问。",
                                f"建议先查看申请 /approval {site['reference']}",
                                f"同意 /approve {site['reference']} 或拒绝 /reject {site['reference']}",
                            ))
                        reply = {**address, "method": "sendMessage", "text": notice}
                    else:
                        reply = {
                            **address,
                            "method": "sendMessage",
                            "text": (readable("/status", report) if "research_gap" in report or "skill_error" in report else
                                     intervention(string_field(report, "status"), ctx.run_id) or "任务状态 " + string_field(report, "status")),
                        }
                else:
                    reply = build_reply(self.db, self.routes(ctl, chat, project), req, raise_verification=True)
                    if reply["method"] == "sendDocument":
                        final_result = True
                        if not row.get("raw_reply"):
                            report = load_document(string_field(document(reply["document"]), "content"))
                            reply = _command_reply(address, "/result", report, run=ctx.run_id)
                    if row.get("admission_refused") and not self.db.workflow_runs.find_one({"_id": ctx.run_id}, {"_id": 1}):
                        terminal = True
                        if not self.db.user_requests.find_one({"_id": req, "worker_blocker": {"$exists": True}}, {"_id": 1}):
                            reply = {**address, "method": "sendMessage", "text": f"计划未受理，请核对项目和 Worker 设置。\n任务 {ctx.run_id}"}
            except (RecoveryError, VerifierError, ValueError, KeyError, OSError) as exc:
                if quiet:
                    failures = min(9, int(str(row.get("verification_failures", 0))) + 1)
                    _ = self.db.bot_jobs.update_one({"_id": req}, {"$set": {"verification_failures": failures,
                        "delivery_status": "WAITING_VERIFICATION", "next_check": time.time() + min(300, 1 << failures)}})
                    if failures < 6:
                        continue
                final_result = False
                terminal = False
                verification_pending = True
                text = "成果验证器运行异常" if isinstance(exc, VerifierError) else "任务或成果未能通过核验"
                reply = {
                    **address, "method": "sendMessage",
                    "text": text + "，已暂缓交付，将自动复核。",
                }
            if not final_result and reply["method"] == "sendMessage" and isinstance(
                sent.get("message_id"), int
            ):
                _ = reply.pop("reply_parameters", None)
                reply.update(method="editMessageText", message_id=sent["message_id"])
            with (membership_access(ctl.actor.principal, project, shared=True),
                  membership_access(owner.actor.principal, project, shared=True) if owner.actor.principal != ctl.actor.principal else nullcontext()):
                try:
                    current = self.control(chat)
                    if "schedule_key" in row:
                        _ = self.final_job_owner(row, current, chat)
                    if current.actor.principal != ctl.actor.principal:
                        raise PermissionError("Chat identity changed")
                    workspace = current.config(project).projects[project].project
                    if ProjectWorkers.key(project, workspace) != workspace_key:
                        raise PermissionError("Project workspace changed")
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
                key = req + "/result" if final_result or attachment else f"{req}/notice/{version + 1}/{fingerprint}"
                if final_result or attachment:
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
                elif not waiting:
                    unset = {"verification_failures": "", "next_check": "", "wait_kind":"", "wait_since":""}
                _ = self.db.bot_jobs.update_one(
                    {"_id": req, "done": {"$ne": True}},
                    {"$set": changes, **({"$unset": unset} if unset else {})},
                )

    def recover_notifications(self) -> None:
        """Reopen old successful runs when every sent update was an edit to the same initial message."""
        marker = {"_id": f"bot-verification-retry-v1/{self.access.bot_id}"}
        if self.db.controller_upgrades.find_one(marker) or self.db.restore_control.find_one({"_id": "activation"}, {"_id": 1}):
            return
        for row in self.db.bot_jobs.find({"bot_id": self.access.bot_id, "delivery_status": "SENT", "done": True,
                                          "final_only": {"$ne": True}, "number": {"$exists": True}}):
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
        try:
            batch = self.bot.call(
                "getUpdates",
                {
                    "offset": row.get("next", 0),
                    "timeout": 2,
                    "allowed_updates": ["message", "callback_query"],
                },
            )
        except PollUnavailable:
            # Leave the offset unchanged. The independent outbox keeps running.
            time.sleep(3)
            return
        updates = TypeAdapter(list[Document]).validate_python(batch)
        for update in updates:
            self.message(update, defer_reply=True)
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
        db = mongo.get_default_database()
        access_file = Path(os.environ["AIOS_ACCESS_FILE"])
        binding = binding_for(access_file)
        supervisor = Supervisor(db, access_file, binding) if binding else None
        gateway = Gateway(db, cfg, policy, access, bot, supervisor)
        gateway.enable_dialogue()
        gateway.recover_sends()
        finished = threading.Event()

        def notify() -> None:
            gateway.recover_notifications()
            pulse = 0.0
            while not finished.is_set():
                gateway.refresh()
                if time.monotonic() >= pulse:
                    heartbeat(db, "telegram")
                    pulse = time.monotonic() + 30
                _ = finished.wait(2)

        def install() -> None:
            while not finished.is_set():
                if not gateway.install_next():
                    _ = finished.wait(1)

        def manage() -> None:
            while not finished.is_set():
                if not gateway.manage_next():
                    _ = finished.wait(1)

        def converse() -> None:
            while not finished.is_set():
                if not gateway.dialogue_next():
                    _ = finished.wait(0.5)

        with ThreadPoolExecutor(max_workers=5) as pool:
            background = [
                pool.submit(notify),
                pool.submit(install),
                pool.submit(manage),
                pool.submit(converse),
            ]
            if supervisor:
                background.append(pool.submit(supervisor.run, finished))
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
