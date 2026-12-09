"""Daily project task plans and durable submission of one occurrence at a time."""

import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, ValidationError, field_validator
from pymongo import ReturnDocument
from pymongo.collection import Collection
from pymongo.database import Database

from core.control import Access, Control, membership_access
from core.controller_config import Config
from core.documents import Document, document, string_field
from core.emergency import EmergencyStop, action_window, private_state_dir
from core.locks import ResourceBusy, locked
from core.project_budget import ProjectLimitReached
from core.project_models import ProjectDataDenied, ProjectModels
from core.project_workers import ProjectWorkers
from core.team_policy import Management, PolicyModel, TeamRequest, digest, safe_name

Operation = Literal["pause", "resume", "delete"]
PAGE_SIZE = 10


class ScheduleConflict(ValueError):
    """Safe message for a missing, changed or conflicting plan."""


class DailySchedule(PolicyModel):
    local_time: Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
    timezone: Annotated[str, Field(min_length=1, max_length=128)]
    task: TeamRequest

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
                and (stamp > now) == future
                and datetime.fromtimestamp(stamp, zone) == local
            ):
                return stamp
            day += step

    def day(self, stamp: int) -> date:
        return datetime.fromtimestamp(stamp, ZoneInfo(self.timezone)).date()


def indexes(db: Database[Document]) -> None:
    _ = db.project_schedules.create_index([("enabled", 1), ("next_at", 1), ("_id", 1)])
    _ = db.project_schedules.create_index(
        [("principal_id", 1), ("project_id", 1), ("workspace", 1), ("name", 1)],
        unique=True,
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
    return digest([row["instance"], row.get("spec"), row["enabled"]])


def _view(row: Document) -> Document:
    return {
        "revision": _revision(row),
        **{
            k: row.get(k)
            for k in ("name", "spec", "enabled", "next_at", "last", "paused_reason")
        },
    }


def _pause_schedule(rows: Collection[Document], key: str, reason: str) -> Document:
    saved = rows.find_one_and_update(
        {"_id": key},
        {
            "$set": {"enabled": False, "next_at": None, "paused_reason": reason},
            "$unset": {"pending_at": ""},
        },
        return_document=ReturnDocument.AFTER,
    )
    assert saved is not None
    return saved


def schedules(
    ctl: Control, project: str, after: str = ""
) -> tuple[list[Document], str | None]:
    query = _scope(ctl, project)
    if after:
        query["name"] = {"$gt": safe_name(after)}
    rows = list(
        ctl.db.project_schedules.find(query).sort("name", 1).limit(PAGE_SIZE + 1)
    )
    next_name = (
        string_field(rows[PAGE_SIZE - 1], "name") if len(rows) > PAGE_SIZE else None
    )
    return [_view(row) for row in rows[:PAGE_SIZE]], next_name


def schedule(
    ctl: Control,
    project: str,
    name: str,
    change: DailySchedule | Operation | None = None,
    *,
    create_only: bool = False,
    revision: str | None = None,
) -> Document:
    name = safe_name(name)
    with membership_access(ctl.actor.principal, project, shared=True):
        scope = _scope(ctl, project)
        key = digest([scope, name])
        rows = ctl.db.project_schedules
        with locked(
            private_state_dir() / ("schedule-" + key[:2] + ".lock"),
            shared=change is None,
        ):
            old = rows.find_one({"_id": key})
            if change is None:
                if old is None:
                    raise ValueError("Schedule unavailable")
                return _view(old)
            with action_window():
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
                    _ = rows.delete_one({"_id": key})
                    return {"name": name, "deleted": True}
                if isinstance(change, DailySchedule):
                    spec = change
                    enabled = old is None or old["enabled"] is True
                    ProjectModels.load(
                        ctl.db, string_field(scope, "workspace")
                    ).check_data(spec.task.data_class)
                else:
                    assert old is not None
                    if change == "pause":
                        return _view(
                            _pause_schedule(rows, key, "paused")
                            if old["enabled"]
                            else old
                        )
                    try:
                        spec = DailySchedule.model_validate(old.get("spec"))
                    except ValidationError:
                        raise ScheduleConflict(
                            "计划配置已失效，请先在控制台修正配置再恢复。"
                        ) from None
                    enabled = True
                raw = spec.model_dump(mode="json")
                if old and old.get("spec") == raw and old["enabled"] == enabled:
                    return _view(old)
                last = document((old or {}).get("last") or {})
                now = int(time.time())
                next_at = (
                    spec.occurrence(now, future=True, omit_day=str(last.get("day", "")))
                    if enabled
                    else None
                )
                fields: Document = {
                    "spec": raw,
                    "enabled": enabled,
                    "next_at": next_at,
                    "paused_reason": None if enabled else "paused",
                }
                saved = rows.find_one_and_update(
                    {"_id": key},
                    {
                        "$set": fields,
                        "$unset": {"pending_at": ""},
                        "$setOnInsert": {
                            **scope,
                            "name": name,
                            "instance": uuid4().hex,
                        },
                    },
                    upsert=True,
                    return_document=ReturnDocument.AFTER,
                )
                assert saved is not None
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
            result = ctl.submit(
                project, request, spec.task, schedule_workspace=workspace
            )
            last.update(status="submitted", run_id=result["run_id"])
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
                    "next_at": spec.occurrence(
                        max(now, int(time.time())), future=True, omit_day=day
                    ),
                },
                "$unset": {"pending_at": ""},
            },
        )
    return True
