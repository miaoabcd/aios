"""Deployment budgets shared by all identities operating on one project workspace."""

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.documents import Document, is_string_list, string_field
from core.project_models import ProjectModels
from core.project_workers import ProjectWorkers
from core.team_policy import PolicyModel, digest

Limit = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
Resource = Literal["daily_calls", "daily_events", "disk_bytes"]


class ProjectLimits(PolicyModel):
    daily_calls: Limit | None = None
    daily_events: Limit | None = None
    disk_bytes: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)] | None = None


class ProjectLimitReached(RuntimeError):
    def __init__(self, resource: Resource):
        self.resource: Resource = resource
        super().__init__(resource)


def utc_day() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def disk_usage(root: Path, paths: tuple[Path, ...], limit: int) -> Document:
    """Verify a dedicated bounded filesystem, including existing nested mount points."""
    if root == Path("/") or root.resolve() != root or not root.is_mount():
        raise ProjectLimitReached("disk_bytes")
    device = root.stat().st_dev
    for path in paths:
        if (
            not path.is_absolute()
            or path.resolve() != path
            or not path.is_relative_to(root)
        ):
            raise ProjectLimitReached("disk_bytes")
        existing = path
        while not existing.exists():
            existing = existing.parent
        if existing.stat().st_dev != device:
            raise ProjectLimitReached("disk_bytes")
    # A nested mount could redirect writes even when the configured directories share st_dev.
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        raw = line.split(" ", 5)[4]
        mounted = Path(
            re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), raw)
        )
        if mounted != root and mounted.is_relative_to(root):
            raise ProjectLimitReached("disk_bytes")
    stats = os.statvfs(root)
    capacity = stats.f_blocks * stats.f_frsize
    if not 0 < capacity <= limit:
        raise ProjectLimitReached("disk_bytes")
    return {
        "capacity_bytes": capacity,
        "available_bytes": stats.f_bavail * stats.f_frsize,
    }


def charge_id(key: str, operation: str) -> str:
    """Name the record of one operation charged to a project budget."""
    return digest([key, operation])


def _last_charge(db: Database[Document], key: str, day: str) -> tuple[int, int, int]:
    row = db.project_charges.find_one(
        {"project": key, "day": day},
        {"calls": 1, "events": 1, "used_events": 1},
        sort=[("events", -1)],
    )
    if not row:
        return 0, 0, 0
    sequence = int(str(row["events"]))
    return sequence, int(str(row["calls"])), int(str(row.get("used_events", sequence)))


def refund_model_charge(db: Database[Document], charge: str) -> None:
    """Append an idempotent credit to the original UTC day, even after later charges."""
    charges = db.project_charges
    original = charges.find_one({"_id": charge}, {"project": 1, "day": 1})
    if not original:
        return
    project = string_field(original, "project")
    day = string_field(original, "day")
    credit = charge_id(charge, "refund")
    while True:
        sequence, calls, used = _last_charge(db, project, day)
        if charges.find_one({"_id": credit}, {"_id": 1}):
            return
        if calls < 1 or used < 1:
            raise ValueError("Project charge counters cannot cover this refund")
        try:
            _ = charges.insert_one(
                {
                    "_id": credit,
                    "project": project,
                    "day": day,
                    "refund_of": charge,
                    "events": sequence + 1,
                    "used_events": used - 1,
                    "calls": calls - 1,
                }
            )
            return
        except DuplicateKeyError:
            continue


class ProjectBudget:
    def __init__(
        self,
        db: Database[Document],
        project: str,
        workspace: Path,
        artifacts: Path | None,
    ):
        self.db: Database[Document] = db
        self.project: str = project
        self.workspace: Path = workspace
        self.artifacts: Path | None = artifacts
        self.key: str = digest([project, str(self.workspace)])

    def model_policy(self) -> ProjectModels:
        return ProjectModels.load(
            self.db, ProjectWorkers.key(self.project, self.workspace)
        )

    def configure(
        self, policy: ProjectLimits, extra_paths: tuple[Path, ...] = ()
    ) -> Document:
        settings: Document = {"_id": self.key, "limits": policy.model_dump()}
        if policy.disk_bytes is not None:
            root = self.workspace
            if not root.is_absolute():
                raise ValueError("Project volume requires an absolute workspace")
            while not root.is_mount():
                root = root.parent
            settings["disk_root"] = str(root)
            settings["extra_paths"] = [str(path) for path in extra_paths]
            _ = self._disk(settings, policy)
        _ = self.db.project_limits.create_index("disk_root", unique=True, sparse=True)
        _ = self.db.project_charges.create_index(
            [("project", 1), ("day", 1), ("events", -1)], unique=True
        )
        try:
            _ = self.db.project_limits.replace_one(
                {"_id": self.key}, settings, upsert=True
            )
        except DuplicateKeyError:
            raise ValueError(
                "Another project already owns this budget volume"
            ) from None
        return self.status()

    def _disk(self, row: Document, policy: ProjectLimits) -> Document | None:
        if policy.disk_bytes is None:
            return None
        extras = row.get("extra_paths", [])
        if not is_string_list(extras) or self.artifacts is None:
            raise ProjectLimitReached("disk_bytes")
        try:
            return disk_usage(
                Path(string_field(row, "disk_root")),
                (self.workspace, self.artifacts, *map(Path, extras)),
                policy.disk_bytes,
            )
        except OSError as exc:
            raise ProjectLimitReached("disk_bytes") from exc

    def check_disk(self) -> None:
        row = self.db.project_limits.find_one(
            {"_id": self.key, "disk_root": {"$exists": True}}
        )
        if row:
            self._check_space(row, ProjectLimits.model_validate(row["limits"]))

    def _check_space(self, row: Document, policy: ProjectLimits) -> None:
        disk = self._disk(row, policy)
        if disk and disk["available_bytes"] == 0:
            raise ProjectLimitReached("disk_bytes")

    def status(self) -> Document:
        row = self.db.project_limits.find_one({"_id": self.key}) or {}
        policy = ProjectLimits.model_validate(row.get("limits", {}))
        day = utc_day()
        _, calls, events = _last_charge(self.db, self.key, day)
        try:
            disk = self._disk(row, policy)
        except (OSError, ProjectLimitReached):
            disk = {"status": "unavailable"}
        return {
            "configured": bool(row),
            "limits": policy.model_dump(),
            "day_utc": day,
            "calls": calls,
            "events": events,
            "disk": disk,
        }

    def reserve(self, operation: str, *, call: bool = False) -> None:
        ident = charge_id(self.key, operation)
        charges = self.db.project_charges
        while row := self.db.project_limits.find_one({"_id": self.key}):
            policy = ProjectLimits.model_validate(row["limits"])
            self._check_space(row, policy)
            day = utc_day()
            sequence, calls, events = _last_charge(self.db, self.key, day)
            if charges.find_one({"_id": ident}, {"_id": 1}):
                return
            if call and policy.daily_calls is not None and calls >= policy.daily_calls:
                raise ProjectLimitReached("daily_calls")
            if policy.daily_events is not None and events >= policy.daily_events:
                raise ProjectLimitReached("daily_events")
            # A unique daily slot commits both counters and the cross-day replay key in one write.
            try:
                _ = charges.insert_one(
                    {
                        "_id": ident,
                        "project": self.key,
                        "day": day,
                        "calls": calls + int(call),
                        "events": sequence + 1,
                        "used_events": events + 1,
                    }
                )
                return
            except DuplicateKeyError:
                continue
