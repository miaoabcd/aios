"""Telegram commands for the current principal's daily project schedules."""

from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from core.control import Control
from core.documents import Document, document, is_document, string_field
from core.project_schedules import DailySchedule, schedule, schedules
from core.team_policy import TeamRequest

_USAGE = "用法：/schedule daily 名称 HH:MM 时区 [public|internal|restricted] 任务说明，或 /schedule show|pause|resume|delete 名称。"


def _summary(row: Document, *, detail: bool = False) -> str:
    raw = row.get("spec")
    try:
        spec = DailySchedule.model_validate(raw)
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
        else "已暂停"
    )
    heading = (
        f"{row['name']} · 每天 {spec.local_time} {spec.timezone} · 下次 {next_label}"
    )
    return heading + (
        f"\n任务（{spec.task.data_class}）：{spec.task.objective}" if detail else ""
    )


def schedule_command(ctl: Control, project: str, cmd: str, args: str) -> str:
    if cmd == "/schedules":
        items, cursor = schedules(ctl, project, args.strip())
        lines = [_summary(row) for row in items]
        if cursor:
            lines.append("下一页：/schedules " + cursor)
        return "\n".join(lines) or "当前项目暂无你的定时任务。"
    words = args.split(maxsplit=4)
    if len(words) == 5 and words[0] == "daily":
        _, name, clock, zone, objective = words
        grade, *rest = objective.split(maxsplit=1)
        if grade in ("public", "internal", "restricted"):
            if not rest:
                return _USAGE
            task = TeamRequest.model_validate(
                {"objective": rest[0], "data_class": grade}
            )
        else:
            task = TeamRequest(objective=objective)
        spec = DailySchedule(local_time=clock, timezone=zone, task=task)
        return _summary(schedule(ctl, project, name, spec, create_only=True))
    if len(words) == 2:
        action, name = words
        if action == "show":
            row = schedule(ctl, project, name)
            lines = [_summary(row, detail=True)]
            if row.get("paused_reason"):
                lines.append("暂停原因：" + string_field(row, "paused_reason"))
            if row["last"]:
                last = document(row["last"])
                lines.append(f"上次 {last['day']}：{last['status']}")
                if last.get("run_id"):
                    lines.append("查看进度 /status " + string_field(last, "run_id"))
                    lines.append("查看成果 /result " + string_field(last, "run_id"))
            return "\n".join(lines)
        if action in ("pause", "resume", "delete"):
            if action == "delete":
                _ = schedule(ctl, project, name, "delete")
                return f"已删除定时任务 {name}。"
            return _summary(
                schedule(ctl, project, name, "pause" if action == "pause" else "resume")
            )
    return _USAGE
