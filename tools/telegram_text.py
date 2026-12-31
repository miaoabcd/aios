"""Plain-language presentation and read-only project questions in Telegram private chat."""

import re
from typing import cast

from core.documents import Document, document, is_document
from core.project_overview import overview_text

_LABELS = {"project": "项目", "project_id": "项目", "mode": "协作模式", "agent": "Worker", "role": "职责",
           "roles": "可承担职责", "status": "状态", "tasks": "任务数", "assigned": "已分配", "principal": "成员",
           "engine": "引擎", "model": "模型", "resources": "资源", "resource": "资源", "run_id": "任务 ID",
           "objective": "目标", "reference": "引用", "next": "下一页", "name": "名称", "summary": "摘要",
           "account_id": "账号", "directory": "目录", "review": "审核意见", "tests": "测试", "patch": "补丁",
           "google_drive": "Drive 交付", "worker_id": "Worker", "worker": "Worker", "kind": "类型", "access": "访问方式"}
_JSON = re.compile(
    r"(?:^|[，,。；;！!\n]|并且|然后)\s*(?:我(?:要|想要)|请)?(?:用|以|返回|显示|给我|输出|提供|查看|要看)"
    + r"(?:一下|我|格式|的|成|为|原始|\s)*(?:json|jason)(?![a-z])"
    + r"|(?:^|[,.!;\n])\s*(?:please )?(?:show|return|give me|respond|reply|output) (?:in |as )?(?:raw )?json\b",
    re.IGNORECASE,
)
_SUBJECT = re.compile(r"项目|交付品|交付物|工作流|这个工程|定时任务|定时计划|主题位|长文主题|主控模型|备用模型|调度模型|"
                      + r"worker|woker|\bproject\b|\bschedules?\b", re.IGNORECASE)
_QUESTION = re.compile(r"描述|介绍|列出|告诉|查询|查看|看看|是什么|是干什么|做什么|有哪些|有几个|哪些|怎样|怎么样|如何|"
                       + r"怎么|什么|多少|谁|几点|什么时候|[？?]|\b(what|which|who|when|how|describe|explain|list|show|tell)\b", re.IGNORECASE)
_ACTION = re.compile(r"(?:^|[，,。；;]|帮我|请|然后|并且|先|再)\s*(?:把|将|修改|更换|新增|创建|新建|删除|安装|实现|编写|"
                     + r"写|交付|生成|调研|运行|执行|导出|更新|修复)|\b(?:change|create|delete|install|implement|write|export|fix)\b", re.IGNORECASE)


def project_question(text: str, project: str) -> bool:
    related = _SUBJECT.search(text) or (project and project.casefold() in text.casefold())
    return bool(related and _QUESTION.search(text) and not _ACTION.search(text))


def raw_request(text: str) -> bool:
    negative = re.search(r"(?:不要|不用|无需|别)(?:返回|用|给我|显示|原始|\s)*(?:json|jason)|(?:no|without) (?:raw )?json",
                         text, re.IGNORECASE)
    return bool(_JSON.search(text)) and not negative


def _plain(value: object, depth: int = 0) -> str:
    if is_document(value):
        lines: list[str] = []
        for key, item in value.items():
            body = _plain(item, depth + 1)
            lines.append(f"{_LABELS.get(key, key)}：{body}")
        return ("\n" + "  " * depth).join(lines) or "暂无"
    if isinstance(value, (list, tuple)):
        parts = [_plain(item, depth + 1) for item in cast(list[object], value)]
        separator = "\n" if depth == 0 or any("\n" in part for part in parts) else "、"
        return separator.join(parts) or "暂无"
    if value is None:
        return "未设置"
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def intervention(state: str, run: str) -> str:
    if state == "needs_reconciliation":
        return (f"任务 {run} 的执行记录需要核对。可能已有外部写入。\n"
                f"建议先查看 /logs {run}，请管理员在控制台核对结果并决定恢复或关闭。请勿重新提交。")
    reason = {
        "waiting_master": "主控暂不可用。建议先检查主备模型登录和服务状态。",
        "waiting_worker": "Worker 暂不可用。建议先核对登录、角色、可用实例及浏览器状态。",
        "waiting_policy": "资料策略阻止了执行。建议请管理员核对项目允许的资料等级和模型。",
        "waiting_budget": "项目额度不足。建议等待额度恢复或联系管理员调整限额。",
        "paused": "任务已暂停。建议确认是否继续原任务。",
    }.get(state)
    if not reason:
        return ""
    return f"{reason}\n处理后继续原任务 /resume {run}\n如需停止 /stop {run}"


def drive_problem(drive: Document) -> str:
    state = str(drive.get("state"))
    return {
        "pending": "Drive 正在等待上传。",
        "retry": "Drive 上传遇到临时故障，系统会继续重试。",
        "needs_authorization": "Drive 授权失效，请管理员重新授权原交付目录。",
        "needs_permission": "Drive 缺少写入权限，请管理员恢复原目录权限并重新连接。",
        "blocked": "Drive 交付受阻，请核对交付目录、文件和项目设置。",
        "disconnected": "Drive 绑定已变化，请管理员核对交付目录。",
        "no_documents": "未找到可上传的交付文件。",
        "needs_reconciliation": "Drive 交付结果待核对，暂不重复上传。",
    }.get(state, "请管理员检查 Drive 交付记录。")


def readable(cmd: str, value: object) -> str:
    if cmd == "/agents" and isinstance(value, list):
        lines: list[str] = []
        for agent in cast(list[object], value):
            if is_document(agent):
                lines.append(f"• {agent.get('agent_id')}（{agent.get('engine')}）\n"
                             + f"  可承担岗位：{_plain(agent.get('roles'))}。当前可用：{_plain(agent.get('eligible_roles'))}。")
        return "\n".join(lines) or "当前项目没有可用 Worker。"
    if not is_document(value):
        return _plain(value)
    if value.get("status") == "paused" and value.get("skill_error"):
        return f"任务已暂停。{value['skill_error']}\n修复后继续原任务 /resume {value['run_id']}"
    if cmd == "/project" and "workers" in value:
        return overview_text(value)
    if cmd == "/use" and "project" in value:
        return f"已切换到项目 {value['project']}。"
    if (cmd in ("/status", "/result", "/resume", "/pause") and value.get("status") == "paused"
            and is_document(gap := value.get("research_gap"))):
        step = {"draft-1":"写作","draft-polished-1":"润色","fact-check-posts-1":"审核"}.get(str(gap.get("step")))
        if str(gap.get("step", "")).startswith("fact-check-posts-"):
            step = "审核"
        if step and not gap.get("preserved"):
            return (f"短帖{step}暂停 · 第 {gap['attempt']} 次 · {gap['reason']}。未上传。\n"
                    f"继续原任务 /resume {value['run_id']}\n停止 /stop {value['run_id']}")
        reason = {"browser":"浏览器读取中断", "worker":"调研员未返回有效结果", "deadline":"调研时间已用完",
                  "rounds":"调研和补采轮次已用完"}.get(str(gap.get("reason")), str(gap.get("reason","可核实的选题不足")))
        count, minimum = int(str(gap["accepted"])), int(str(gap["minimum"]))
        lines = [f"短帖{step or '调研'}暂停 · 第 {gap.get('attempt', 1)} 次 · {reason}。",
                 f"已保留 {count}/{minimum} 个选题" + (f"，还差 {minimum-count} 个。" if count < minimum else "。")]
        if target := int(str(gap.get("feed_minimum", 0))):
            used = int(str(gap["signals"]))
            lines.append(f"其中指定来源 {used}/{target} 个" + (f"，还差 {target-used} 个。" if used < target else "，已达标。"))
        if gap.get("preserved"):
            lines.append(f"已保存 {gap['preserved']} 篇初稿，未上传。继续后核验选题并补齐缺稿。")
            if gap.get("missing"):
                lines.append("待补文件：" + _plain(gap["missing"]))
        else:
            lines.append("尚未写作，未上传。继续后会重新核验已有线索并补采。")
        lines.extend([f"继续原任务 /resume {value['run_id']}",
                      f"停止 /stop {value['run_id']}"])
        return "\n".join(lines)
    if cmd in ("/status", "/result", "/resume", "/pause") and value.get("run_id"):
        help_text = intervention(str(value.get("status")), str(value["run_id"]))
        if help_text:
            details = {k: v for k, v in value.items() if k not in ("status", "run_id")}
            return help_text + ("\n" + _plain(details) if details else "")
    if cmd in ("/status", "/result") and value.get("status") == "polish_failed":
        return f"正文润色失败。本轮未送审，未上传。{value.get('reason', '')}\n建议核对润色技能和模型后重新提交修订要求。也可保留原稿，不再处理。\n任务 {value['run_id']}"
    if cmd in ("/result", "/status") and isinstance(value.get("post_reviews"), list):
        posts = cast(list[Document], value["post_reviews"])
        drive = document(value["google_drive"]) if is_document(value.get("google_drive")) else {}
        files = {str(f.get("slot")): f for f in cast(list[Document], drive.get("files", []))}
        passed = sum(p["verdict"] == "pass" for p in posts)
        lines = [f"逐篇审核 · {passed}/{len(posts)} 篇通过"]
        if isinstance(notice := value.get("post_interruption"), str):
            lines.append(notice)
        if isinstance(coverage := value.get("source_coverage"), str):
            lines.append(coverage)
        for p in posts:
            slot = str(p["slot"])
            decision = "通过" if p["verdict"] == "pass" else "退稿"
            lines.append(f"{slot} · {p['title']} · {decision}")
            if slot in files and drive.get("state") == "uploaded":
                lines.append(str(files[slot]["url"]))
            if p["verdict"] == "revise":
                reason = " ".join(str(p["reason"]).split())
                lines.extend([reason if len(reason) <= 120 else reason[:119] + "…", f"/retry_post {value['run_id']} {slot}"])
        if drive.get("state") == "uploaded" and "sources" in files:
            lines.append(str(files["sources"].get("name", "来源索引")) + " " + str(files["sources"]["url"]))
        elif drive:
            lines.append(drive_problem(drive) if drive.get("state") != "uploaded" else "Drive 文件已上传。")
        if drive.get("workspace_error"):
            lines.append(str(drive["workspace_error"]))
        return "\n".join(lines)
    if cmd in ("/result", "/status") and value.get("status") == "changes_required" and value.get("mode") == "editorial":
        feedback = value.get("feedback")
        reason = feedback.get("text") if is_document(feedback) else None
        lines = ["审核失败 · 最终退稿", str(reason or "请查看最终审核意见。")]
        drive = value.get("google_drive")
        if is_document(drive) and drive.get("review_status") == "rejected":
            state = drive.get("state")
            if state == "uploaded":
                lines.extend(["退稿已归档到 Google Drive", _plain(drive.get("files", []))])
                if drive.get("workspace_error"):
                    lines.append(str(drive["workspace_error"]))
            elif state in ("pending", "retry"):
                lines.append("退稿等待上传到 Google Drive。")
            else:
                lines.append("Drive 退稿归档状态：" + str(state) + (" · " + str(drive["error"]) if drive.get("error") else ""))
        lines.append("建议回复这条消息，说明要保留的观点和修改方向，或保留退稿，不再处理。")
        if value.get("run_id"):
            lines.append("任务 " + str(value["run_id"]))
        return "\n\n".join(lines)
    if cmd == "/result" and value.get("status") == "completed":
        proofs = value.get("worker_results")
        texts: list[str] = []
        if isinstance(value.get("summary"), str) and value["summary"]:
            texts.append(str(value["summary"]))
        elif isinstance(proofs, list):
            for proof in cast(list[object], proofs):
                if is_document(proof) and isinstance(proof.get("text"), str) and proof["text"]:
                    texts.append(str(proof["text"]))
        if value.get("disagreements"):
            texts.append("待商榷的观点\n" + _plain(value["disagreements"]))
        drive = value.get("google_drive")
        if is_document(drive) and drive.get("state") != "uploaded":
            return "成果已核验，尚未交付。"+ drive_problem(drive) + (
                "\n任务 " + str(value["run_id"]) if value.get("run_id") else ""
            )
        if is_document(drive) and drive.get("files"):
            texts.append("Drive 交付\n" + _plain(drive["files"]))
            if drive.get("workspace_error"):
                texts.append(str(drive["workspace_error"]))
        return "\n\n".join(texts) or "任务已完成，成果材料已核验。"
    if cmd == "/result" and value.get("status") == "review_received":
        return "修复已审核。\n" + _plain({k: value[k] for k in ("review", "tests", "patch") if k in value})
    return _plain(value)


def page_text(text: str, page: int, command: str) -> str:
    # UTF-16 units bound Telegram's message size even for astral emoji.
    if len(text.encode("utf-16-le")) <= 6800:
        return text if page == 1 else "没有这一页。"
    start = 0
    chunk = ""
    for index in range(1, page + 1):
        chunk = text[start:start + 3400]
        if len(chunk.encode("utf-16-le")) > 6800:
            chunk = chunk.encode("utf-16-le")[:6800].decode("utf-16-le", errors="ignore")
        if not chunk:
            return "没有这一页。"
        if start + len(chunk) == len(text):
            return chunk if index == page else "没有这一页。"
        split = chunk.rfind("\n", len(chunk) // 2)
        if split >= 0:
            chunk = chunk[:split + 1]
        start += len(chunk)
    return chunk.rstrip() + f"\n\n继续阅读：{command} {page + 1}"
