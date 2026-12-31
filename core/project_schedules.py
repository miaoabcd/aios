"""Project task schedules and durable submission of one occurrence at a time."""

import time
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, ValidationError, field_validator, model_validator
from pymongo import ReturnDocument
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.control import Access, Control, membership_access
from core.controller_config import Config
from core.documents import Document, document, is_document, string_field
from core.emergency import EmergencyStop, action_window, private_state_dir
from core.identifiers import Name
from core.locks import ResourceBusy, locked
from core.project_budget import ProjectLimitReached
from core.project_models import ProjectDataDenied, ProjectModels
from core.project_products import PinnedSkill, ProjectProducts
from core.project_workers import ProjectWorkers
from core.team_policy import Management, PolicyModel, TeamRequest, digest, safe_name

Operation = Literal["pause", "resume", "delete"]
PAGE_SIZE = 10
# The upper bound keeps a ballot and its commands inside one Telegram message.
MAX_CHOICES = 8


def series_selector(name: str) -> str:
    # Numeric commands already issued by older Telegram clients.
    prefix, sep, suffix = name.rpartition("-")
    return suffix if sep and prefix == "longform" and suffix.isascii() and suffix.isdecimal() else name


class ScheduleConflict(ValueError):
    """Safe message for a missing, changed or conflicting plan."""


def _is_none(value: object) -> bool:
    return value is None


def _is_false(value: object) -> bool:
    return value is False


class PitchResearch(PinnedSkill):
    worker: Name | None = Field(default=None, exclude_if=_is_none)
    days: int = Field(strict=True, ge=1, le=31)
    pool_size: int = Field(strict=True, ge=2, le=15)


class ScheduleSummary(PolicyModel):
    local_time: Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
    timezone: Annotated[str, Field(min_length=1, max_length=128)]
    weekdays: tuple[Annotated[int, Field(strict=True, ge=1, le=7)], ...] | None = Field(
        default=None, min_length=1, max_length=7, exclude_if=_is_none
    )
    # None is an ordinary schedule. An empty brief reserves an inactive topic slot.
    weekly_selection: bool = Field(default=False, exclude_if=_is_false)
    pitch_research: PitchResearch | None = Field(default=None, exclude_if=_is_none)
    candidate_count: int | None = Field(default=None, strict=True, ge=2, le=MAX_CHOICES, exclude_if=_is_none)
    candidate_language: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"\S", exclude_if=_is_none)
    issue_label: str | None = Field(default=None, min_length=1, max_length=40, pattern=r"^[\w -]+$", exclude_if=_is_none)
    topic: str | None = Field(default=None, max_length=4096, exclude_if=_is_none)

    @field_validator("weekdays")
    @classmethod
    def ordered_days(cls, value: tuple[int, ...] | None) -> tuple[int, ...] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("Each weekday must be selected once")
        return tuple(sorted(value)) if value else None

    @field_validator("topic")
    @classmethod
    def strip_topic(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value: str) -> str:
        try:
            _ = ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(
                "Use an installed IANA time zone, for example Asia/Shanghai"
            ) from None
        return value


class DailySchedule(ScheduleSummary):
    task: TeamRequest
    product: str | None = Field(default=None, min_length=1, max_length=64, exclude_if=_is_none)

    def scheduled_task(self) -> TeamRequest:
        if not self.topic:
            return self.task
        return TeamRequest.model_validate({
            **self.task.model_dump(), "objective": self.task.objective + "\n\nEditorial topic brief:\n" + self.topic
        })

    @model_validator(mode="after")
    def check_objective_length(self):
        if self.pitch_research and (
            not self.weekly_selection or self.task.data_class != "public" or self.task.account_reads
            or self.pitch_research.pool_size < (self.candidate_count or 3)
        ):
            raise ValueError("Pitch research requires public weekly selection, no account reads and enough events")
        if self.weekly_selection and (self.topic is None or not self.product or not self.weekdays or len(self.weekdays) != 1):
            raise ValueError("Weekly editorial selection needs a topic slot, a product and one weekday")
        if not self.weekly_selection and any((self.candidate_count, self.candidate_language, self.issue_label)):
            raise ValueError("Candidate and issue settings require weekly selection")
        if self.topic:
            _ = self.scheduled_task()
        return self

    def occurrence(self, now: int, *, future: bool, omit_day: str = "") -> int:
        zone = ZoneInfo(self.timezone)
        day = datetime.fromtimestamp(now, zone).date()
        hour, minute = map(int, self.local_time.split(":"))
        step = timedelta(days=1 if future else -1)
        while True:
            local = datetime.combine(day, datetime.min.time(), zone).replace(
                hour=hour, minute=minute
            )
            stamp = int(local.timestamp())
            # Round-trip excludes nonexistent wall times. fold=0 chooses the first repeated time.
            if (
                day.isoformat() != omit_day
                and (self.weekdays is None or day.isoweekday() in self.weekdays)
                and (stamp > now) == future
                and datetime.fromtimestamp(stamp, zone) == local
            ):
                return stamp
            day += step

    def day(self, stamp: int) -> date:
        return datetime.fromtimestamp(stamp, ZoneInfo(self.timezone)).date()


def indexes(db: Database[Document]) -> None:
    _ = db.editorial_ballots.create_index([("state", 1), ("next", 1)])
    _ = db.editorial_ballots.create_index([("workspace", 1), ("day", -1)])
    _ = db.editorial_ballots.create_index("reference", sparse=True, unique=True)
    _ = db.editorial_ballots.create_index("batches.reference", sparse=True)
    _ = db.editorial_ballots.create_index("run_id", sparse=True)
    _ = db.editorial_ballots.create_index("notify_at", sparse=True)
    _ = db.editorial_ballots.create_index("refresh_notify_at", sparse=True)
    _ = db.editorial_ballots.create_index("selection_notify_at", sparse=True)
    _ = db.editorial_ballots.create_index([("series_key", 1), ("day", -1)], sparse=True)
    _ = db.workflow_runs.create_index([("series_episode.key", 1), ("series_episode.number", -1)], sparse=True)
    _ = db.project_schedules.create_index("failure_notice.next", sparse=True)
    _ = db.project_schedules.create_index([("enabled", 1), ("next_at", 1), ("_id", 1)])
    _ = db.project_schedules.create_index(
        [("principal_id", 1), ("project_id", 1), ("workspace", 1), ("name", 1)],
        unique=True,
    )
    _ = db.project_schedules.create_index(
        [("project_id", 1), ("workspace", 1), ("name", 1)],
        unique=True, partialFilterExpression={"spec.topic": {"$type": "string"}},
        name="project_topic_slot",
    )
    _ = db.project_schedules.create_index(
        [("workspace", 1), ("project_id", 1), ("name", 1)],
        partialFilterExpression={"shared_caption": {"$type": "string"}},
        name="project_shared_captions",
    )


def _scope(ctl: Control, project: str) -> Document:
    ctl.human()
    ctx = ctl.context(project)
    return {
        "principal_id": ctl.actor.principal,
        "project_id": project,
        "workspace": ProjectWorkers.key(project, ctx.project),
    }


def _revision(row: Document) -> str:
    spec = row.get("spec")
    parts = [row["instance"], spec, row["enabled"]]
    if "shared_caption" in row:
        parts.append(row["shared_caption"])
    if is_document(spec) and spec.get("topic") is not None:
        parts.append(row.get("paused_reason"))
    return digest(parts)


def _view(row: Document) -> Document:
    return {
        "revision": _revision(row),
        **{
            k: row.get(k)
            for k in ("name", "spec", "enabled", "next_at", "last", "paused_reason")
        },
    }


def _pause_schedule(rows: Collection[Document], key: str, reason: str) -> Document:
    changes: Document = {"enabled": False, "next_at": None, "paused_reason": reason}
    if reason in ("invalid_schedule", "access_revoked"):
        changes["failure_notice"] = {"status": reason, "next": 0, "day": str(time.time_ns())}
    saved = rows.find_one_and_update(
        {"_id": key},
        {
            "$set": changes,
            "$unset": {"pending_at": ""},
        },
        return_document=ReturnDocument.AFTER,
    )
    assert saved is not None
    return saved


def schedules(
    ctl: Control, project: str, after: str = "", *, shared: bool = False
) -> tuple[list[Document], str | None]:
    query = _scope(ctl, project)
    if shared:
        query = _shared_scope(ctl, query)
    if after:
        query["name"] = {"$gt": safe_name(after)}
    rows = list(
        ctl.db.project_schedules.find(query).sort("name", 1).limit(PAGE_SIZE + 1)
    )
    next_name = (
        string_field(rows[PAGE_SIZE - 1], "name") if len(rows) > PAGE_SIZE else None
    )
    return [_view(row) for row in rows[:PAGE_SIZE]], next_name


def _shared_scope(ctl: Control, scope: Document) -> Document:
    ctl.admin()
    return {"project_id": scope["project_id"], "workspace": scope["workspace"],
            "$or": [{"shared_caption": {"$type": "string"}}, {"spec.topic": {"$type": "string"}}]}


def _topic_query(ctl: Control, project: str) -> Document:
    scope = _scope(ctl, project)
    return {"project_id": project, "workspace": scope["workspace"],
            "spec.topic": {"$type": "string"}}


def _topic_view(row: Document) -> Document:
    spec = document(row["spec"])
    return {
        "name": row["name"], "enabled": row["enabled"], "next_at": row.get("next_at"), "paused_reason": row.get("paused_reason"),
        "revision": _revision(row),
        "spec": {k: spec[k] for k in ("local_time", "timezone", "weekdays", "topic", "weekly_selection", "candidate_count", "candidate_language", "issue_label", "pitch_research") if k in spec},
    }


def topic_schedules(ctl: Control, project: str) -> list[Document]:
    with membership_access(ctl.actor.principal, project, shared=True):
        rows = ctl.db.project_schedules.find(_topic_query(ctl, project)).sort("name", 1)
        return [_topic_view(row) for row in rows]


def _next_slot(spec: DailySchedule, row: Document | None) -> int:
    last = document((row or {}).get("last") or {})
    return spec.occurrence(int(time.time()), future=True, omit_day=str(last.get("day", "")))


def set_topic(ctl: Control, project: str, name: str, brief: str, *, revision: str) -> Document:
    name = safe_name(name)
    rows = ctl.db.project_schedules
    with membership_access(ctl.actor.principal, project, shared=True):
        query = {**_topic_query(ctl, project), "name": name}
        slot = rows.find_one(query, {"_id": 1})
        if slot is None:
            raise ScheduleConflict("这个主题位已删除，请重新查看 /topics。")
        key = string_field(slot, "_id")
        with locked(private_state_dir() / ("schedule-" + key[:2] + ".lock")), action_window():
            row = rows.find_one({**query, "_id": key})
            if row is None or _revision(row) != revision:
                raise ScheduleConflict("计划已变更或已删除，请重新打开后操作。")
            current = document(row["spec"])
            spec = DailySchedule.model_validate({**current, "topic": brief})
            if spec.topic == current["topic"]:
                return _topic_view(row)
            if row.get("pending_at") is not None:
                raise ScheduleConflict("本次任务正在登记。请稍后重新打开主题位再设置。")
            if spec.topic:
                ProjectModels.load(ctl.db, string_field(query, "workspace")).check_data(spec.task.data_class)
            fields: Document = {"spec.topic": spec.topic}
            if not spec.topic and current["topic"]:
                fields["series_generation"] = uuid4().hex
            if spec.topic and row.get("paused_reason") == "awaiting_topic":
                fields.update(enabled=True, next_at=_next_slot(spec, row), paused_reason=None)
            elif not spec.topic and row["enabled"]:
                fields.update(enabled=False, next_at=None, paused_reason="awaiting_topic")
            saved = rows.find_one_and_update(
                {**query, "_id": key, "enabled": row["enabled"], "paused_reason": row.get("paused_reason")},
                {"$set": fields}, return_document=ReturnDocument.AFTER,
            )
            if saved is None:
                raise ScheduleConflict("计划状态已变更，请重新查看 /topics。")
            return _topic_view(saved)


def schedule(
    ctl: Control,
    project: str,
    name: str,
    change: DailySchedule | Operation | None = None,
    *,
    create_only: bool = False,
    revision: str | None = None,
    shared: bool = False,
    caption: str | None = None,
) -> Document:
    name = safe_name(name)
    with membership_access(ctl.actor.principal, project, shared=True):
        scope = _scope(ctl, project)
        key = digest([scope, name])
        rows = ctl.db.project_schedules
        lookup: Document = {"_id": key}
        owner = ctl.actor.principal
        if shared:
            query = {**_shared_scope(ctl, scope), "name": name}
            matches = list(rows.find(query, {"principal_id": 1, "instance": 1}).limit(2))
            if len(matches) != 1 or create_only:
                raise ScheduleConflict("未找到唯一的同名项目共享计划。")
            key = string_field(matches[0], "_id")
            owner = string_field(matches[0], "principal_id")
            lookup = {**query, "_id": key, "instance": matches[0]["instance"]}
        with membership_access(owner, project, shared=True) if owner != ctl.actor.principal else nullcontext(), locked(
            private_state_dir() / ("schedule-" + key[:2] + ".lock"),
            shared=change is None and caption is None,
        ):
            old = rows.find_one(lookup)
            if shared and old is None:
                raise ScheduleConflict("共享计划已变更，请重新打开后操作。")
            if caption is not None:
                ctl.admin()
                if shared or old is None or change is not None or (caption and not 1 <= len(caption.strip()) <= 300):
                    raise ScheduleConflict("请选择自己的已有计划，并提供 1 至 300 字的公开说明。")
                if not caption and document(old["spec"]).get("topic") is not None:
                    raise ScheduleConflict("项目主题位由成员共享，不能转为个人计划。")
                update: Document = {"$set": {"shared_caption": caption.strip()}} if caption else {"$unset": {"shared_caption": ""}}
                with action_window():
                    saved = rows.find_one_and_update(lookup, update, return_document=ReturnDocument.AFTER)
                    if saved is None:
                        raise ScheduleConflict("计划已变更。")
                    return _view(saved)
            if change is None:
                if old is None:
                    raise ValueError("Schedule unavailable")
                return _view(old)
            topic_guard = (locked(private_state_dir() / ("topic-series-" + string_field(scope, "workspace") + ".lock"), shared=True)
                           if isinstance(change, DailySchedule) and change.topic is not None else nullcontext())
            with action_window(), topic_guard:
                if shared and old and old.get("pending_at") is not None:
                    raise ScheduleConflict("本次任务正在登记，请稍后重新打开计划。")
                if revision is not None and (old is None or _revision(old) != revision):
                    raise ScheduleConflict("计划已变更或已删除，请重新打开后操作。")
                if (
                    create_only
                    and old is not None
                    and isinstance(change, DailySchedule)
                    and old.get("spec") != change.model_dump(mode="json")
                ):
                    raise ScheduleConflict("同名计划已存在，请打开已有计划进行编辑。")
                if old is None and not isinstance(change, DailySchedule):
                    raise ValueError("Schedule unavailable")
                if change == "delete":
                    if not rows.delete_one(lookup).deleted_count:
                        raise ScheduleConflict("计划已变更或已删除，请重新打开后操作。")
                    return {"name": name, "deleted": True}
                if isinstance(change, DailySchedule):
                    spec = change
                    if old and document(old["spec"]).get("weekly_selection") and (change.weekly_selection or "weekly_selection" not in change.model_fields_set):
                        previous_spec = document(old["spec"])
                        carry = {k: previous_spec[k] for k in ("weekly_selection", "candidate_count", "candidate_language", "issue_label", "pitch_research")
                                 if k in previous_spec and k not in change.model_fields_set}
                        spec = DailySchedule.model_validate({**change.model_dump(), **carry})
                    if shared and old and owner != ctl.actor.principal:
                        previous = DailySchedule.model_validate(old["spec"])
                        if spec.task.account_reads != previous.task.account_reads:
                            raise ScheduleConflict("跨创建者编辑须保留原有账号读取设置。")
                        if bool(previous.task.account_reads) and spec.task != previous.task:
                            raise ScheduleConflict("使用创建者专属账号的任务说明和分工只能由创建者修改。")
                    if spec.task.deliverable_kind != "none" or spec.product:
                        catalog = ProjectProducts.load(ctl.db, string_field(scope, "workspace"))
                        if (spec.product or catalog.products) and (spec.task.deliverable_kind != "files"
                                or not any(spec.product in product.names for product in catalog.products)):
                            raise ScheduleConflict("请选择项目已登记的成品，并使用文件交付。")
                        product = next((p for p in catalog.products if spec.product in p.names), None)
                        if spec.pitch_research and (not product or not product.editorial or not product.browser):
                            raise ScheduleConflict("选题调研需要已配置项目浏览器的编辑成品。")
                        if product and product.editorial:
                            if spec.task.mode not in (None, "editorial"):
                                raise ScheduleConflict("此成品需要 editorial 独立审核工作流。")
                            spec = spec.model_copy(update={"task": product.workflow(spec.task)})
                    if spec.pitch_research and (worker := spec.pitch_research.worker):
                        agent = ctl.policy.agents.get(worker)
                        roster = ProjectWorkers.load(ctl.db, project, ctl.context(project).project)
                        if (worker in spec.task.assignments.values() or not agent or not agent.enabled
                                or ("researcher" if agent.engine == "gemini" else "operator") not in agent.roles
                                or "public" not in agent.data_classes
                                or not roster.includes(worker) or not roster.allows_model(worker, agent)):
                            raise ScheduleConflict("请选择独立且可处理公开资料的浏览器 Worker 或 Gemini 调研 Worker。")
                    if spec.topic is not None:
                        allowed = ProjectProducts.load(ctl.db, string_field(scope, "workspace")).topic_series
                        if allowed is not None and name not in allowed:
                            raise ScheduleConflict("该名称不在本项目已配置的主题位中。")
                    enabled = spec.topic != "" and (
                        old is None or old["enabled"] is True or old.get("paused_reason") == "awaiting_topic"
                    )
                    ProjectModels.load(
                        ctl.db, string_field(scope, "workspace")
                    ).check_data(spec.task.data_class)
                else:
                    assert old is not None
                    if change == "pause":
                        return _view(
                            _pause_schedule(rows, key, "paused")
                            if old["enabled"] or old.get("paused_reason") == "awaiting_topic"
                            else old
                        )
                    try:
                        spec = DailySchedule.model_validate(old.get("spec"))
                    except ValidationError:
                        raise ScheduleConflict(
                            "计划配置已失效，请先在控制台修正配置再恢复。"
                        ) from None
                    if spec.topic == "":
                        raise ScheduleConflict("请先设置长文主题。")
                    enabled = True
                raw = spec.model_dump(mode="json")
                if old and old.get("spec") == raw and old["enabled"] == enabled:
                    return _view(old)
                fields: Document = {
                    "spec": raw,
                    "enabled": enabled,
                    "next_at": _next_slot(spec, old) if enabled else None,
                    "paused_reason": None if enabled else (
                        "awaiting_topic" if spec.topic == "" and (old or {}).get("paused_reason") in (None, "awaiting_topic")
                        else "paused"
                    ),
                }
                if old and document(old["spec"]).get("topic") and not spec.topic:
                    fields["series_generation"] = uuid4().hex
                if old and "shared_caption" in old and document(document(old["spec"])["task"]).get("objective") != spec.task.objective:
                    fields["shared_caption"] = "项目共享计划（任务说明已更新）"
                try:
                    saved = rows.find_one_and_update(
                        lookup,
                        {
                            "$set": fields,
                            "$unset": {"pending_at": ""},
                            "$setOnInsert": {
                                **scope,
                                "name": name,
                                "instance": uuid4().hex,
                            },
                        },
                        upsert=not shared,
                        return_document=ReturnDocument.AFTER,
                    )
                except DuplicateKeyError:
                    raise ScheduleConflict("这个项目的主题位已由其他计划所有者管理。") from None
                if saved is None:
                    raise ScheduleConflict("计划已变更或已删除，请重新打开后操作。")
                return _view(saved)


def human_control(
    db: Database[Document],
    cfg: Config,
    policy: Management,
    access: Access,
    principal: str,
    project: str,
    workspace: str,
) -> Control | None:
    for actor in dict.fromkeys((*access.tokens.values(), *access.telegram.values())):
        if actor.principal != principal or actor.service:
            continue
        ctl = Control(db, cfg, policy, actor)
        try:
            if _scope(ctl, project)["workspace"] == workspace:
                return ctl
        except EmergencyStop:
            raise
        except (PermissionError, ValueError):
            # A removed or invalid binding cannot authorize a fire under another workspace.
            continue
    return None


def fire_due(
    db: Database[Document], cfg: Config, policy: Management, access: Access
) -> bool:
    """Process one productive batch, or finish scanning the currently due plans."""
    return any(fire_due_batches(db, cfg, policy, access))


def fire_due_batches(
    db: Database[Document], cfg: Config, policy: Management, access: Access
) -> Iterator[bool]:
    """Yield after each bounded page so the orchestrator can also service recovery."""
    due: Document = {"enabled": True, "next_at": {"$lte": int(time.time())}}
    query = due.copy()
    batch_size = 16
    while True:
        rows = list(
            db.project_schedules.find(
                query, {"principal_id": 1, "project_id": 1, "next_at": 1}
            )
            .sort([("next_at", 1), ("_id", 1)])
            .limit(batch_size)
        )
        completed = False
        for row in rows:
            try:
                completed = (
                    _fire(db, cfg, policy, access, row, due, int(time.time()))
                    or completed
                )
            except ResourceBusy:
                continue
            except EmergencyStop:
                yield completed
                return
        yield completed
        if len(rows) < batch_size:
            return
        # Continue beyond locked rows, including plans with identical deadlines.
        last = rows[-1]
        query["$or"] = [
            {"next_at": {"$gt": last["next_at"]}},
            {"next_at": last["next_at"], "_id": {"$gt": last["_id"]}},
        ]


def register_final_summary(
    db: Database[Document], access: Access, plan: Document, spec: DailySchedule, request: str, run_id: str
) -> None:
    chat = plan.get("final_chat")
    # Large Telegram chat IDs decode as bson.Int64, a subclass of int.
    if not isinstance(chat, int) or isinstance(chat, bool):
        return
    recipient = access.telegram.get(str(chat))
    if not (recipient and recipient.admin and access.bot_id and plan.get("shared_caption")
            and spec.task.data_class == "public" and not spec.task.account_reads):
        return
    if not db.team_requests.find_one({
        "_id": run_id, "request_id": request, "project_id": plan["project_id"],
        "review_each_post": True, "principal_id": plan["principal_id"],
    }, {"_id": 1}):
        return
    _ = db.bot_jobs.update_one({"_id": request}, {"$setOnInsert": {
        "kind": "team", "bot_id": access.bot_id, "chat": chat, "project": plan["project_id"], "principal": recipient.principal,
        "workspace_key": plan["workspace"], "final_only": True, "schedule_key": plan["_id"], "schedule_instance": plan["instance"],
        "schedule_owner": plan["principal_id"], "watched_request": request, "run_id": run_id,
    }}, upsert=True)


def _fire(
    db: Database[Document],
    cfg: Config,
    policy: Management,
    access: Access,
    row: Document,
    due: Document,
    now: int,
) -> bool:
    rows = db.project_schedules
    key, principal, project = (
        string_field(row, k) for k in ("_id", "principal_id", "project_id")
    )
    with (
        membership_access(principal, project, shared=True, wait=False),
        locked(private_state_dir() / ("schedule-" + key[:2] + ".lock"), wait=False),
        action_window(),
    ):
        current = rows.find_one({"_id": key, **due})
        if current is None:
            return False
        workspace = string_field(current, "workspace")
        ctl = human_control(db, cfg, policy, access, principal, project, workspace)
        if ctl is None:
            _ = _pause_schedule(rows, key, "access_revoked")
            return True
        try:
            spec = DailySchedule.model_validate(current.get("spec"))
        except ValidationError:
            _ = _pause_schedule(rows, key, "invalid_schedule")
            return True
        if spec.topic == "":
            _ = _pause_schedule(rows, key, "awaiting_topic")
            return True
        pending = current.get("pending_at")
        slot = (
            int(str(pending))
            if pending is not None
            else spec.occurrence(now, future=False)
        )
        # Pin the date before touching intake. A retry across midnight uses the same request.
        if pending is None:
            _ = rows.update_one({"_id": key}, {"$set": {"pending_at": slot}})
        day = spec.day(slot).isoformat()
        request = "daily-" + string_field(current, "instance") + "-" + day
        last: Document = {"day": day, "scheduled_at": slot}
        try:
            if spec.weekly_selection:
                week = spec.day(slot).isocalendar()
                # Finish any project-wide ballot opened by an earlier release on its original terms.
                legacy = digest([workspace, week.year, week.week])
                if not db.editorial_ballots.find_one({"_id": legacy}, {"_id": 1}):
                    series = string_field(current, "name")
                    ballot = digest([workspace, series, week.year, week.week])
                    _ = db.editorial_ballots.update_one({"_id": ballot}, {"$setOnInsert": {
                        "workspace": workspace, "project": project, "series": series, "schedule_instance": current["instance"],
                        "day": day, "state": "queued", "next": 0, "expires": spec.occurrence(slot, future=True),
                    }}, upsert=True)
                last.update(status="weekly_selection")
            else:
                result = ctl.submit(
                    project, request, spec.scheduled_task(), schedule_workspace=workspace, schedule_day=day, schedule_product=spec.product
                )
                last.update(status="submitted", run_id=result["run_id"])
                register_final_summary(db, access, current, spec, request, string_field(result, "run_id"))
        except ProjectDataDenied:
            last.update(status="policy_denied")
        except ProjectLimitReached as exc:
            last.update(status="budget_denied", limit=exc.resource)
        except EmergencyStop:
            raise
        except (ValueError, PermissionError):
            last.update(status="submission_refused")
        _ = rows.update_one(
            {"_id": key},
            {
                "$set": {
                    "last": last,
                    **({"failure_notice": {**last, "next": 0}}
                       if last["status"] in ("policy_denied", "budget_denied", "submission_refused") else {}),
                    "next_at": spec.occurrence(
                        max(now, int(time.time())), future=True, omit_day=day
                    ),
                },
                "$unset": {"pending_at": ""},
            },
        )
    return True
