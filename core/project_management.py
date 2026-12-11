"""Translate a human's project management instruction into a scoped configuration edit."""

from typing import Literal

from pydantic import Field, TypeAdapter

from core.control import Control, membership_access
from core.documents import Document, document, string_field
from core.emergency import action_window, epoch
from core.identifiers import Name
from core.project_schedules import DailySchedule, ScheduleConflict, schedule
from core.project_workers import WORKER_EFFORTS, ProjectWorkers
from core.team_policy import ROUTES, DataClass, Mode, PolicyModel, Role

_USAGE = "用法：/manage worker <Worker> <调整要求> 或 /manage schedule <共享计划名> <调整要求>。"


class Change(PolicyModel):
    field: Literal["time", "timezone", "weekdays", "workflow", "assignment", "task", "model", "effort", "enabled", "candidate_count", "candidate_language", "issue_label"]
    value: str = Field(min_length=1, max_length=8192)
    role: Role | None = None


class Changes(PolicyModel):
    changes: list[Change] = Field(max_length=12)
    clarification: str = Field(default="", max_length=300)


def edit_project(ctl: Control, project: str, args: str, request: str, *, workspace: str, started: int) -> str:
    ctl.admin()
    grades: tuple[DataClass, ...] = ("public", "internal", "restricted")
    grade: DataClass = "public"
    prefix = args.split(maxsplit=1)
    if len(prefix) == 2 and prefix[0] in grades:
        grade = TypeAdapter(DataClass).validate_python(prefix[0])
        args = prefix[1]
    parts = args.split(maxsplit=2)
    if len(parts) != 3 or parts[0] not in ("schedule", "worker"):
        return _USAGE
    category, target, instruction = parts
    _ = TypeAdapter(Name).validate_python(target)
    team = ctl.team(project, request)
    ctx = team.ctx
    if ProjectWorkers.key(project, ctx.project) != workspace or started != epoch():
        raise PermissionError("Project binding changed")
    roster = ProjectWorkers.load(ctl.db, project, ctx.project)
    snapshot: Document
    current: Document = {}
    if category == "worker":
        agent = ctl.policy.agents.get(target)
        if not agent or not agent.enabled:
            raise ValueError("Unknown project worker")
        snapshot = {"enabled": roster.includes(target), "model": roster.model_for(target), "effort": roster.effort_for(target),
                    "models": sorted(agent.models), "efforts": WORKER_EFFORTS[agent.engine]}
        allowed = "model, effort (inherit resets the field), enabled (true or false)"
    else:
        current = schedule(ctl, project, target, shared=True)
        spec = DailySchedule.model_validate(current["spec"])
        grade = grades[max(grades.index(grade), grades.index(spec.task.data_class))]
        snapshot = {"time": spec.local_time, "timezone": spec.timezone, "weekdays": spec.weekdays,
                    "workflow": spec.task.mode, "assignments": spec.task.assignments,
                    "workers": {n: sorted(a.roles) for n, a in ctl.policy.agents.items() if a.enabled and roster.includes(n)}}
        if spec.weekly_selection:
            snapshot.update(candidate_count=spec.candidate_count or 3, candidate_language=spec.candidate_language, issue_label=spec.issue_label)
        allowed = ("time HH:MM, timezone IANA, weekdays comma-separated ISO 1..7 or daily, workflow, "
                   + "assignment (role and worker name, auto removes that assignment), task (verbatim new objective)")
        if spec.weekly_selection:
            allowed += ", candidate_count (2..8), candidate_language, issue_label (inherit clears optional text)"
    decision = team.manager.decide(ctx.run_id, grade, {
        "instruction": instruction, "target": target, "current": snapshot, "allowed_fields": allowed,
        "operation": "Translate only explicit changes requested to this one target. For ambiguous, unsupported, or read-only requests "
                     + "return no changes and a short clarification in the user's language. Preserve unmentioned settings.",
    }, Changes)
    if decision.clarification or not decision.changes:
        return decision.clarification or "请说明要修改的字段和新值。"
    changed = [(item.field, item.role) for item in decision.changes]
    if len(changed) != len(set(changed)) or any(c.role and c.field != "assignment" for c in decision.changes):
        raise ValueError("Conflicting changes")
    with membership_access(ctl.actor.principal, project, shared=True), action_window():
        ctl.admin()
        if started != epoch() or ProjectWorkers.key(project, ctl.context(project).project) != workspace:
            raise PermissionError("Configuration binding changed")
        if category == "worker":
            workers: Document = document(roster.model_dump(mode="json")["workers"] or {}) if roster.workers is not None else {
                name: None for name, agent in ctl.policy.agents.items() if agent.enabled}
            options: Document = {"model": roster.model_for(target), "effort": roster.effort_for(target)}
            enabled = roster.includes(target)
            for edit in decision.changes:
                if edit.field == "enabled" and edit.value in ("true", "false"):
                    enabled = edit.value == "true"
                elif edit.field in ("model", "effort"):
                    options[edit.field] = None if edit.value == "inherit" else edit.value
                else:
                    raise ValueError("Unsupported worker configuration")
            if not enabled and any(c.field != "enabled" for c in decision.changes):
                raise ValueError("Enable this worker before configuring it")
            if enabled:
                workers[target] = options
            else:
                _ = workers.pop(target, None)
            if (enabled, options["model"], options["effort"]) != (roster.includes(target), roster.model_for(target), roster.effort_for(target)):
                updated = ProjectWorkers.model_validate({"workers": workers})
                updated.save(ctl.db, project, ctx.project, ctl.policy, previous=roster)
            return f"{project} · {target}：{'启用' if enabled else '停用'}，模型 {options['model'] or '默认'}，推理强度 {options['effort'] or '默认'}。"
        spec = DailySchedule.model_validate(current["spec"])
        raw: Document = spec.model_dump(mode="json")
        task = document(raw["task"])
        for edit in decision.changes:
            value = edit.value.strip()
            if edit.field == "time":
                raw["local_time"] = value
            elif edit.field == "candidate_count" and spec.weekly_selection:
                raw["candidate_count"] = int(value)
            elif edit.field in ("candidate_language", "issue_label") and spec.weekly_selection:
                raw[edit.field] = None if value == "inherit" else value
            elif edit.field == "timezone":
                raw["timezone"] = value
            elif edit.field == "weekdays":
                raw["weekdays"] = None if value == "daily" else [int(d) for d in value.split(",")]
            elif edit.field == "workflow":
                task["mode"] = TypeAdapter(Mode).validate_python(value)
            elif edit.field == "assignment" and edit.role:
                assignments = document(task["assignments"])
                if value == "auto":
                    _ = assignments.pop(edit.role, None)
                else:
                    agent = ctl.policy.agents.get(value)
                    active = ProjectWorkers.load(ctl.db, project, ctx.project)
                    if not agent or not agent.enabled or edit.role not in agent.roles or not active.includes(value):
                        raise ScheduleConflict("这个 Worker 无法在项目中承担指定职责。")
                    assignments[edit.role] = value
            elif edit.field == "task" and value and value in instruction:
                task["objective"] = value
            else:
                raise ValueError("Unsupported schedule configuration")
        updated_spec = DailySchedule.model_validate(raw)
        task_spec = updated_spec.task
        mode = task_spec.mode or ("study" if task_spec.requests_study() else ROUTES[task_spec.task_kind()])
        _ = team.workflow_roles(task_spec, mode)
        if task_spec.resources and (mode not in ("single", "pipeline", "study", "editorial")
                                    or (mode == "study" and any(not r.startswith("browser:") for r in task_spec.resources))):
            raise ScheduleConflict("所选工作流与计划的浏览器或桌面资源不兼容。")
        _ = schedule(ctl, project, target, updated_spec, revision=string_field(current, "revision"), shared=True)
        details = "，".join(f"{c.role or c.field}={c.value[:120]}" for c in decision.changes)
        return f"{project} · 已更新共享计划 {target}。{details}"
