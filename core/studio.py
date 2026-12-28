"""Project-scoped production desk. Only an independently enrolled producer can run jobs."""

import hashlib
import math
import os
import re
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from pymongo.errors import DuplicateKeyError

from core.attachments import attachment_bytes, open_attachment
from core.control import Control, membership_access
from core.documents import Document, is_string_list, load_document, string_field
from core.emergency import action_window, epoch
from core.google_drive import DriveProject
from core.project_budget import ProjectBudget
from core.project_workers import ProjectWorkers
from core.team_policy import digest

MAX_UPLOAD = 20 * 1024 * 1024
WAIT_INTERVAL = 30 * 60
PROGRESS_INTERVAL = 10 * 60
WAITING = ("queued", "waiting_gpu", "requesting")
FINISHED = ("done", "cancelled", "failed", "inspect")
LABELS = {
    "queued": "已排队",
    "running": "处理中",
    "waiting_gpu": "等待算力",
    "requesting": "申请算力",
    "rendering": "制作中",
    "releasing": "回收算力",
    "reviewing": "质检中",
    "delivering": "交付中",
    "cancelled": "已停止",
    "failed": "未完成",
    "inspect": "需要复核",
    "done": "已完成",
}
HELP = """项目制作台
/studio plan <创意> 生成分镜和提示词
发送图片或视频，说明填 /studio asset，保存为制作素材
/studio first <图片编号> <创意> 从首帧开始
/studio reference <素材编号,素材编号> <创意> 参考外观或动作，可只用一项
最多三张图、三段视频，每段 2–15 秒，合计最多 15 秒。确认开拍后会将处理过的素材传至云端，视频去声。
发送视频或视频文件，说明填 /studio analyze，分析后返回三个方向
/studio remix <分析编号> <1–3> [补充要求] 生成原创分镜
/studio list 查看近期记录
/studio show <编号> 查看完整结果
/studio stop <制作编号> 停止排队、分镜技术返修或制作
只提交可以交给项目模型的公开素材，上传上限 20 MiB。"""
CONFIRM = "/studio render <分镜编号> CONFIRM 确认计费制作，请先核对分镜和计费说明。"


class StudioError(ValueError):
    """Fixed text safe to show a user."""


def summary(row: Document) -> Document:
    state = string_field(row, "state")
    label = "正在停止" if row.get("stop") and state not in FINISHED else LABELS[state]
    return {
        "id": row["_id"],
        "action": row["action"],
        "state": state,
        "label": label,
        "detail": row.get("detail", ""),
        "text": row.get("text", ""),
        "production": row.get("production"),
        "kind": row.get("kind"),
        "choices": row.get("choices", []) if row["action"] == "library" else [],
    }


def receipt(row: Document) -> str:
    data = summary(row)
    return "\n".join(
        str(v)
        for v in (
            f"{row['project_id']} · {data['action']} {data['id']} · {data['label']}",
            data["detail"],
            data["text"],
        )
        if v
    )


def validate_id(key: str) -> str:
    if not re.fullmatch("[a-f0-9]{16}", key):
        raise StudioError("请使用制作台返回的 16 位编号。")
    return key


class Desk:
    def __init__(self, ctl: Control, project: str):
        ctl.human()
        ctx = ctl.context(project)
        self.ctl: Control = ctl
        self.project: str = project
        self.key: str = ProjectWorkers.key(project, ctx.project)
        self.profile: Document = (
            ctl.db.studio_profiles.find_one({"_id": self.key}) or {}
        )
        self.enabled: bool = bool(self.profile and ctx.artifact_root)
        self.library: bool = self.enabled and self.profile.get("library") is True
        self.can_render: bool = self.enabled and (
            ctl.actor.admin or self.profile.get("member_render") is True
        )
        self.inbox: Path = (ctx.artifact_root or ctx.project) / "studio" / "incoming"
        self.scope: Document = {"workspace": self.key, "project_id": project}
        if not ctl.actor.admin:
            self.scope["principal_id"] = ctl.actor.principal

    def help(self) -> str:
        if not self.enabled:
            return "此项目尚未启用制作台。"
        return (
            HELP
            + ("\n/studio library 浏览素材库，查看可选来源\n/studio library use <条目编号> 登记素材\n/studio analyze <视频素材编号> 分析已登记视频" if self.library else "")
            + "\n"
            + (CONFIRM if self.can_render else "开拍需由项目超管确认。")
            + "\n"
            + str(self.profile.get("notice", ""))
        )

    def find(self, key: str) -> Document:
        row = (
            self.ctl.db.studio_jobs.find_one({**self.scope, "_id": validate_id(key)})
            if self.enabled
            else None
        )
        if not row:
            raise StudioError("记录不存在或没有访问权限。")
        return row

    def board(self) -> Document:
        items = (
            [
                summary(row)
                for row in self.ctl.db.studio_jobs.find(self.scope)
                .sort("created", -1)
                .limit(30)
            ]
            if self.enabled
            else []
        )
        return {
            "enabled": self.enabled,
            "can_render": self.can_render,
            "library": self.library,
            "help": self.help(),
            "items": items,
        }

    def materials(self, cmd: str, args: str) -> dict[str, str]:
        parts = args.split(maxsplit=1)
        if len(parts) != 2:
            raise StudioError("请填写素材编号和创意，用英文逗号分隔多个编号。")
        ids = parts[0].split(",")
        if len(ids) > 6 or len(ids) != len(set(ids)):
            raise StudioError("最多六项不同素材。")
        kinds: dict[str, str] = {}
        for key in ids:
            item = self.find(key)
            kind = item.get("kind")
            if (
                (item["action"] != "asset" and not (self.library and item["action"] == "library"))
                or item["state"] != "done"
                or not isinstance(kind, str)
                or kind not in ("image", "video")
            ):
                raise StudioError("请使用已完成登记的制作素材编号。")
            kinds[key] = kind
        if cmd == "first" and list(kinds.values()) != ["image"]:
            raise StudioError("首帧需要且只接受一张图片。")
        if any(list(kinds.values()).count(k) > 3 for k in ("image", "video")):
            raise StudioError("最多三张图片、三段视频。")
        return kinds

    def submit(
        self,
        command: str,
        request: str,
        *,
        payload: bytes | None = None,
        chat: int | None = None,
        bot: int | None = None,
    ) -> Document:
        if not self.enabled:
            raise StudioError("此项目尚未启用制作台。")
        actor = self.ctl.actor
        cmd, _, args = command.strip().partition(" ")
        args = args.strip()
        if cmd == "stop":
            row = self.find(args)
            if row["action"] != "render":
                if "repair_round" not in row or row.get("withdrawn") or row.get("epoch") != epoch():
                    raise StudioError("请指定正在返修的分镜或制作编号。")
                if row["principal_id"] != actor.principal:
                    raise PermissionError("Not your repair")
                with membership_access(actor.principal, self.project, shared=True), action_window():
                    _ = self.ctl.db.studio_jobs.update_one(
                        {**self.scope, "_id": args, "state": "running", "epoch": epoch(),
                         "withdrawn": {"$ne": True}, "principal_id": actor.principal,
                         "repair_round": {"$gte": 0}},
                        {"$set": {"state": "cancelled", "detail": "已停止分镜返修。当前调用结果将丢弃，不会启动后续镜头。",
                                  "notify": bool(row.get("chat"))},
                         "$unset": {"repair_alert": "", "repair": ""}},
                    )
                return self.find(args)
            if row["state"] not in FINISHED:
                _ = self.ctl.db.studio_jobs.update_one(
                    {
                        **self.scope,
                        "_id": args,
                        "state": {
                            "$in": [
                                "queued",
                                "waiting_gpu",
                                "requesting",
                                "rendering",
                                "releasing",
                            ]
                        },
                    },
                    {"$set": {"stop": True}},
                )
            return self.find(args)
        saved_video = self.library and cmd == "analyze" and bool(args) and payload is None
        if cmd == "library" and not self.library:
            raise StudioError("此项目尚未启用素材库。")
        if (cmd in ("analyze", "asset") and not saved_video) != (payload is not None) or cmd not in (
            "library",
            "plan",
            "analyze",
            "asset",
            "first",
            "reference",
            "remix",
            "render",
        ):
            raise StudioError("请检查命令或附件，发送 /studio 查看用法。")
        if (
            len(args) > 4000
            or (cmd == "plan" and not args)
            or (cmd in ("analyze", "asset") and args and not saved_video)
        ):
            raise StudioError(
                "请提供 1–4000 字的创意，上传附件时请填写 /studio analyze 或 /studio asset。"
            )
        if payload is not None and not 0 < len(payload) <= MAX_UPLOAD:
            raise StudioError("请上传不超过 20 MiB 的素材。")
        source: Document = {}
        parent = ""
        if cmd == "remix":
            parts = args.split(maxsplit=2)
            if len(parts) < 2 or parts[1] not in ("1", "2", "3"):
                raise StudioError("用法为 /studio remix <分析编号> <1–3> [补充要求]。")
            parent = parts[0]
        if cmd == "render":
            if not self.can_render:
                raise PermissionError("Producer required")
            if not re.fullmatch("[0-9a-f]{16} CONFIRM", args):
                raise StudioError(CONFIRM)
            parent = args.split()[0]
        request_id = digest([self.key, actor.principal, request])
        ident = (
            digest([self.key, "render", parent])[:16]
            if cmd == "render"
            else request_id[:16]
        )
        checksum = hashlib.sha256(payload).hexdigest() if payload is not None else ""
        row: Document = {
            "_id": ident,
            "workspace": self.key,
            "project_id": self.project,
            "principal_id": actor.principal,
            "admin": actor.admin,
            "request": request_id,
            "action": cmd,
            "args": args,
            "parent": parent,
            "sha": checksum,
            "created": time.time(),
            "state": "queued",
            "epoch": epoch(),
            "chat": chat,
            "bot": bot,
        }
        with (
            membership_access(actor.principal, self.project, shared=True),
            action_window(),
        ):
            ctx = self.ctl.context(self.project)
            if ProjectWorkers.key(self.project, ctx.project) != self.key:
                raise PermissionError("Workspace changed")
            if previous := self.ctl.db.studio_jobs.find_one({"_id": ident}):
                return self.replay(previous, row)
            if cmd in ("first", "reference"):
                _ = self.materials(cmd, args)
            if saved_video:
                if self.materials("reference", args + " analyze") != {args: "video"}:
                    raise StudioError("请选择一个已登记的视频素材编号。")
                row["asset_id"] = args
            if parent:
                source = self.find(parent)
                if source["state"] != "done" or source["action"] not in (
                    ("plan", "remix", "first", "reference")
                    if cmd == "render"
                    else ("analyze",)
                ):
                    raise StudioError("请使用已完成的对应阶段编号。")
            budget = ProjectBudget(
                self.ctl.db, self.project, ctx.project, ctx.artifact_root
            )
            budget.model_policy().check_data("public")
            if cmd == "render":
                if not source.get("plan_hash") or source.get("awaiting_preparation"):
                    raise StudioError("当前记录尚无可制作的分镜，请先完成定妆。")
                binding = DriveProject(self.ctl.db, self.project, ctx.project).binding()
                if not binding:
                    raise StudioError("请先绑定项目 Drive 交付目录。")
                row["binding"] = binding.model_dump()
                row["plan_hash"] = source["plan_hash"]
                # A producer may also generate its own references while planning.
                if source["action"] in ("first", "reference") or "inputs_hash" in source:
                    seal = source.get("inputs_hash")
                    if not isinstance(seal, str) or not re.fullmatch(
                        "[a-f0-9]{64}", seal
                    ):
                        raise StudioError("缺少素材校验信息，请重新生成分镜。")
                    row["inputs_hash"] = seal
            budget.reserve("studio/" + ident)
            if payload is not None:
                self.store(ident, payload, checksum)
            try:
                _ = self.ctl.db.studio_jobs.insert_one(row)
            except DuplicateKeyError:
                return self.replay(self.find(ident), row)
            return row

    def replay(self, previous: Document, row: Document) -> Document:
        # Library checksums are produced asynchronously, not part of the request.
        if any(previous.get(k) != row[k] for k in ("workspace", "project_id", "action", "args")) or (
            row["action"] != "library" and previous.get("sha") != row["sha"]
        ):
            raise StudioError("请求编号已被使用。")
        if (
            previous.get("principal_id") != self.ctl.actor.principal
            and not self.ctl.actor.admin
        ):
            raise PermissionError("Private job")
        return previous

    def store(self, key: str, data: bytes, checksum: str) -> None:
        if self.inbox.resolve() != self.inbox:
            raise ValueError("Unexpected inbox")
        self.inbox.mkdir(parents=True, mode=0o700, exist_ok=True)
        target = self.inbox / key
        with tempfile.NamedTemporaryFile(dir=self.inbox) as f:
            _ = f.write(data)
            f.flush()
            os.fsync(f.fileno())
            try:
                os.link(f.name, target)
            except FileExistsError:
                if (
                    target.is_symlink()
                    or hashlib.sha256(target.read_bytes()).hexdigest() != checksum
                ):
                    raise StudioError("附件记录冲突。") from None

    def _last_stage(self, job: Document) -> str:
        key = validate_id(string_field(job, "_id"))
        try:
            with open_attachment(
                self.inbox.parent,
                f"production/{key}/{key}/progress.json",
                single_link=True,
            ) as stream:
                if os.fstat(stream.fileno()).st_mtime < float(str(job["created"])):
                    return ""
                data = load_document(stream.read(4096))
        except (OSError, ValueError, KeyError, RecursionError, OverflowError):
            return ""
        stage = {
            "dependencies": "准备环境",
            "download": "下载模型",
            "loading": "加载模型",
            "generating": "生成",
            "encoding": "编码",
            "encoded": "取回成片",
        }.get(str(data.get("stage")))
        return f"最后记录在{stage}阶段。" if stage else ""

    def group_progress(self, row: Document) -> str:
        clips = row.get("clips")
        if not is_string_list(clips) or not row.get("sequence_id"):
            return ""
        sequence = self.find(string_field(row, "sequence_id"))
        shots = sequence.get("shot_briefs")
        if (
            sequence.get("group_id") != row["_id"]
            or sequence["principal_id"] != row["principal_id"]
            or not is_string_list(shots)
            or not shots
            or len(clips) > len(shots)
        ):
            return ""
        text = f"已保存 {len(clips)}/{len(shots)} 个镜头。"
        if clips:
            latest = self.find(clips[-1])
            if (
                latest.get("intermediate") == row["_id"]
                and latest["principal_id"] == row["principal_id"]
                and latest.get("shot_verdict") == "revise"
            ):
                text += "最新一镜初评仍建议修改，已保留供剪辑，尚未通过整片验收。"
        if row["state"] == "running":
            text += (
                f"正在推进第 {len(clips) + 1} 镜。"
                if len(clips) < len(shots)
                else "接下来剪辑和复审整片。"
            )
        elif len(clips) == len(shots):
            text += "整片尚未交付。"
        elif row.get("active"):
            text += f"第 {len(clips) + 1} 镜未完成。"
            active = self.find(string_field(row, "active"))
            if active["principal_id"] == row["principal_id"] and active.get(
                "replacement"
            ):
                active = self.find(string_field(active, "replacement"))
            if (
                active["principal_id"] == row["principal_id"]
                and active["action"] == "render"
            ):
                text += self._last_stage(active)
        return text

    def render_notice(self, row: Document, now: float) -> tuple[str, str] | None:
        """Read only the producer's local progress snapshot. Never contact a provider."""
        key = validate_id(string_field(row, "_id"))
        created = float(str(row["created"]))
        if not math.isfinite(created) or not 0 < created <= now:
            return None
        title = f"{self.project} · 制作 {key}"
        if row["state"] == "running" and row["action"] == "library":
            clips = row.get("clips")
            if (
                not is_string_list(clips)
                or not clips
                or row.get("last_clip_notice") == clips[-1]
            ):
                return None
            if progress := self.group_progress(row):
                return (
                    f"clip/{validate_id(clips[-1])}",
                    f"{title}\n{progress}\n/studio show {key}",
                )
            return None
        if row["state"] == "reviewing":
            if row.get("repair_plan"):
                return "retake", (
                    f"{title} · 初审退修，正在修订分镜。\n"
                    "修订通过后会按原授权补拍一次，补拍另计费。\n"
                    f"查看进度 /studio show {key}"
                )
            return (
                "review",
                f"{title} · 生成完成，正在质检。\n查看进度 /studio show {key}",
            )
        root = self.inbox.parent
        prefix = f"production/{key}/{key}/"
        state: Document = {}
        try:
            with open_attachment(
                root, prefix + "state.json", single_link=True
            ) as stream:
                changed = os.fstat(stream.fileno()).st_mtime
                state = load_document(stream.read(16384))
        except FileNotFoundError:
            # A queued job behind another production has no runtime directory yet.
            if row["state"] != "queued":
                return None
            changed = now
        replacement = state.get("download_replacements") == 1 and changed >= created
        if row["state"] == "rendering":
            if state.get("state") != "rendering" or changed < created:
                return None
            if row.get("start_notice") and (not replacement or row.get("replacement_started")):
                detail = string_field(row, "detail").strip()
                if not detail or len(detail) > 512:
                    return None
                if row.get("usage_alert") is not True or row.get("usage_notice"):
                    last = float(str(row.get("progress_at", created)))
                    if not math.isfinite(last) or now - last < PROGRESS_INTERVAL:
                        return None
                    return f"progress/{int(last)}", (
                        f"{title} · 制作进度\n{detail}\n查看进度 /studio show {key}"
                    )
                return "usage", (
                    f"制作用量提醒 · {title}\n{detail}\n"
                    f"查看进度 /studio show {key}\n停止制作 /studio stop {key}"
                )
            # An unsuitable allocation can have a measured rate before hardware inspection.
            billing = load_document(
                attachment_bytes(root, prefix + "billing.json", 4096)
            )
            rate = billing.get("rate")
            gpu = state.get("gpu")
            if (
                billing.get("hardware_pending")
                or not isinstance(rate, (int, float))
                or isinstance(rate, bool)
                or not math.isfinite(rate)
                or rate <= 0
                or not isinstance(gpu, str)
                or not re.fullmatch(r"[a-zA-Z0-9 ._-]{1,48}", gpu)
            ):
                return None
            minutes, seconds = divmod(int(min(changed, now) - created), 60)
            if replacement:
                return "started/replacement", (
                    f"模型下载恢复 · 新实例 {gpu} 已就绪，当前费率 {rate:g} CU/小时。\n"
                    f"{title}\n查看进度 /studio show {key}"
                )
            return "started", (
                f"🎬 已开始制作 · {gpu}\n{title}\n"
                f"排队约 {minutes} 分钟 {seconds} 秒，当前费率 {rate:g} CU/小时。\n"
                f"查看进度 /studio show {key}"
            )
        if state and state.get("state") not in WAITING:
            return None
        if replacement and not row.get("download_notice"):
            return "download_recovery", (
                f"{title} · 模型下载重试未成功，本次未开始推理。\n"
                "原实例已核实释放，正在自动申请一次替代实例。获配后另行计费，无需再次确认。\n"
                f"停止制作 /studio stop {key}"
            )
        last = float(str(row.get("wait_notice_at", created)))
        if not math.isfinite(last) or now - max(created, last) < WAIT_INTERVAL:
            return None
        attempts = state.get("attempts", 0)
        count = (
            f"已申请 {attempts} 次。" if type(attempts) is int and attempts > 0 else ""
        )
        rejected, card = state.get("ineligible_count"), state.get("last_ineligible")
        if type(rejected) is int and rejected > 0 and changed >= created:
            latest = (
                f"（最近为 {card}）"
                if isinstance(card, str) and re.fullmatch(r"[A-Za-z0-9 ._-]{1,32}", card)
                else ""
            )
            count += f"已释放 {rejected} 次不符合要求的显卡{latest}，短暂获配可能计费。\n"
        return f"wait/{int(last)}", (
            f"⏳ 已等待 {int((now - created) // 60)} 分钟\n{title}\n"
            f"{count}仍在等待算力，系统会自动继续，无需重新提交。\n"
            f"停止制作 /studio stop {key}"
        )

    def telegram(
        self,
        args: str,
        chat: int,
        bot: int,
        number: int,
        attachment: Callable[[], bytes] | None,
    ) -> str:
        if not args or not self.enabled:
            return self.help()
        if args == "list":
            return (
                "\n".join(
                    f"{r['_id']} · {r['action']} · {summary(r)['label']}"
                    for r in self.ctl.db.studio_jobs.find(self.scope)
                    .sort("created", -1)
                    .limit(20)
                )
                or "暂无制作记录。"
            )
        if args.startswith("show "):
            return receipt(self.find(args[5:].strip()))
        payload = attachment() if args in ("analyze", "asset") and attachment else None
        row = self.submit(
            args, f"tg/{bot}/{chat}/{number}", payload=payload, chat=chat, bot=bot
        )
        return receipt(row)
