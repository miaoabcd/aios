"""Telegram schedule management for the selected project and human principal."""

from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from core.control import Control, membership_access
from core.documents import Document, document, is_document, string_field
from core.project_schedules import (
    DailySchedule,
    ScheduleSummary,
    schedule,
    schedules,
    series_selector,
    set_topic,
    topic_schedules,
)
from core.project_workers import ProjectWorkers
from core.team_policy import TeamRequest

_USAGE = "用法：/schedule daily 名称 HH:MM 时区 [资料等级] 任务说明，或 /schedule weekly 名称 2,5 HH:MM 时区 [资料等级] 任务说明。"


def _summary(row: Document, *, detail: bool = False) -> str:
    raw = row.get("spec")
    try:
        spec = (DailySchedule.model_validate(raw) if detail or (is_document(raw) and "task" in raw)
                else ScheduleSummary.model_validate(raw))
    except ValidationError:
        zone = raw.get("timezone") if is_document(raw) else None
        label = f"（时区 {zone}）" if isinstance(zone, str) else ""
        return f"{row['name']} · 计划配置已失效{label}，请在控制台修正后恢复。"
    next_at = row.get("next_at")
    next_label = (
        datetime.fromtimestamp(next_at, ZoneInfo(spec.timezone)).isoformat(
            timespec="minutes"
        )
        if isinstance(next_at, int)
        else ("待设置主题" if row.get("paused_reason") == "awaiting_topic" else "已暂停")
    )
    days = "、".join("周" + "一二三四五六日"[d - 1] for d in spec.weekdays) if spec.weekdays else "每天"
    heading = f"{row['name']} · {days} {spec.local_time} {spec.timezone} · 下次 {next_label}"
    if research := spec.pitch_research:
        heading += (f"\n到点由{research.worker or '撰稿人'}先调研近 {research.days} 天的事件，目标 {research.pool_size} 件。"
                    f"核实后提出 {spec.candidate_count or 3} 个候选，成员选定后写作。用 /pitches 查看。")
    elif spec.weekly_selection:
        heading += f"\n到点生成 {spec.candidate_count or 3} 个候选，成员选定后执行。用 /pitches 查看。"
    if spec.topic:
        heading += "\n主题：" + spec.topic
    return heading + (
        f"\n任务（{spec.task.data_class}）：{spec.task.objective}" if detail and isinstance(spec, DailySchedule) else ""
    )


def schedule_command(ctl: Control, project: str, cmd: str, args: str) -> str:
    parts = args.split(maxsplit=1)
    shared = bool(parts and parts[0] == "shared")
    if shared:
        ctl.admin()
        args = parts[1] if len(parts) > 1 else ""
    if cmd == "/schedules":
        items, cursor = schedules(ctl, project, args.strip(), shared=shared)
        lines = [_summary(row) for row in items]
        if cursor:
            lines.append("下一页：/schedules " + ("shared " if shared else "") + cursor)
        return "\n".join(lines) or "当前项目暂无你的定时任务。"
    words = args.split(maxsplit=4)
    if len(words) == 2 and words[0] == "unshare" and not shared:
        _ = schedule(ctl, project, words[1], caption="")
        return "已将计划 " + words[1] + " 恢复为个人计划。"
    if words and words[0] == "share" and not shared:
        fields = args.split(maxsplit=2)
        if len(fields) == 3:
            _ = schedule(ctl, project, fields[1], caption=fields[2])
            return "已共享计划 " + fields[1] + "。"
        return "用法：/schedule share <自己的计划名> <公开说明>。"
    if words and words[0] in ("daily", "weekly"):
        if shared:
            return "请先创建自己的计划，再用 /schedule share 将其设为共享。"
        weekdays = None
        if words[0] == "weekly":
            weekly = args.split(maxsplit=5)
            if len(weekly) != 6:
                return _USAGE
            _, name, days, clock, zone, objective = weekly
            values = days.split(",")
            if any(d not in "1234567" or len(d) != 1 for d in values) or len(set(values)) != len(values):
                return _USAGE
            weekdays = tuple(int(d) for d in values)
        elif len(words) == 5:
            _, name, clock, zone, objective = words
        else:
            return _USAGE
        options: Document = {}
        prefix, *tail = objective.split(maxsplit=1)
        if prefix in ("public", "internal", "restricted"):
            options["data_class"] = prefix
            objective = tail[0] if tail else ""
        if not objective:
            return _USAGE
        marker, *tail = objective.split(maxsplit=1)
        product = None
        if marker.startswith("product:"):
            product = marker.removeprefix("product:")
            options["deliverable_kind"] = "files"
            objective = tail[0] if tail else ""
        elif marker in ("deliver:files", "deliver:report"):
            options["deliverable_kind"] = marker.removeprefix("deliver:")
            objective = tail[0] if tail else ""
        if not objective:
            return _USAGE
        task = TeamRequest.model_validate({**options, "objective": objective})
        spec = DailySchedule(local_time=clock, timezone=zone, weekdays=weekdays, task=task, product=product)
        return _summary(schedule(ctl, project, name, spec, create_only=True))
    if len(words) == 2:
        action, name = words
        if action == "show":
            row = schedule(ctl, project, name, shared=shared)
            lines = [_summary(row, detail=True)]
            if row.get("paused_reason"):
                lines.append("暂停原因：" + string_field(row, "paused_reason"))
            if row["last"]:
                last = document(row["last"])
                lines.append(f"上次 {last['day']}：{last['status']}")
                if last.get("run_id") and not shared:
                    lines.append("查看进度 /status " + string_field(last, "run_id"))
                    lines.append("查看成果 /result " + string_field(last, "run_id"))
            return "\n".join(lines)
        if action in ("pause", "resume", "delete"):
            if action == "delete":
                _ = schedule(ctl, project, name, "delete", shared=shared)
                return f"已删除定时任务 {name}。"
            return _summary(
                schedule(ctl, project, name, "pause" if action == "pause" else "resume", shared=shared)
            )
    return _USAGE


def topic_command(ctl: Control, project: str, pref_id: str, prefs: Document, cmd: str, args: str) -> str:
    if cmd == "/topics":
        rows = topic_schedules(ctl, project)
        if not rows:
            return "当前项目尚未预设长文主题位。"
        return "\n\n".join(_summary(row) for row in rows) + "\n\n用 /topic <计划名> 设置对应主题。"
    pref = {"_id": pref_id}
    store = ctl.db.bot_preferences
    if args == "cancel":
        _ = store.update_one(pref, {"$unset": {"topic_edit": ""}})
        return "已退出选题设置。"
    workspace = ProjectWorkers.key(project, ctl.context(project).project)
    words = args.split(maxsplit=1)
    edit = prefs.get("topic_edit")
    guided = len(words) == 2 and words[0] == "reply"
    revision = None
    clear = len(words) == 2 and words[0] == "clear"
    if guided:
        if not is_document(edit) or edit.get("project") != project or edit.get("workspace") != workspace:
            if is_document(edit):
                _ = store.update_one({**pref, "topic_edit": edit}, {"$unset": {"topic_edit": ""}})
            return "选题会话已结束。请重新发送 /topic 和主题编号。"
        if edit.get("submitting"):
            return "这次选题输入已被领取。请用 /topics 查看，或重新打开主题位。"
        name, revision = string_field(edit, "name"), string_field(edit, "revision")
    else:
        slot = words[1] if clear else (words[0] if words else "")
        name = slot
    rows = topic_schedules(ctl, project)
    row = next((r for r in rows if r["name"] == name), None)
    if row is None and not guided:
        row = next((r for r in rows if series_selector(string_field(r, "name")) == name), None)
    if row:
        name = string_field(row, "name")
    if row is None:
        if guided:
            _ = store.update_one({**pref, "topic_edit": edit}, {"$unset": {"topic_edit": ""}})
        return "当前项目未预设这个主题位。"
    revision = revision or string_field(row, "revision")
    if len(words) == 1:
        session = {"name": name, "revision": revision, "project": project, "workspace": workspace}
        with membership_access(ctl.actor.principal, project, shared=True):
            if ProjectWorkers.key(project, ctl.context(project).project) != workspace:
                return "项目工作区已变更。请重新打开主题位。"
            _ = store.update_one(pref, {"$set": {"topic_edit": session}}, upsert=True)
        return _summary(row) + "\n请直接发送这个主题的完整描述，也可写关注角度和范围。发送 /topic cancel 退出。"
    brief = "" if clear else words[1]
    claim: Document | None = None
    if guided and is_document(edit):
        claim = {**edit, "submitting": True}
        claimed = store.update_one({**pref, "topic_edit": edit}, {"$set": {"topic_edit": claim}})
        if not claimed.modified_count:
            return "选题会话已结束。请重新发送 /topic 和主题编号。"
    elif is_document(edit):
        _ = store.update_one({**pref, "topic_edit": edit}, {"$unset": {"topic_edit": ""}})
    try:
        saved = set_topic(ctl, project, name, brief, revision=revision)
    except ValidationError:
        if claim is not None:
            _ = store.update_one({**pref, "topic_edit": claim}, {"$set": {"topic_edit": edit}})
        return "主题或计划配置无效。请检查配置或缩短主题后重试。"
    finally:
        if claim is not None:
            _ = store.update_one({**pref, "topic_edit": claim}, {"$unset": {"topic_edit": ""}})
    return ("已保存主题。\n" if brief else "已清空主题。\n") + _summary(saved)
