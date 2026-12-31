"""Project and identity bindings shared by the dashboard, Bot and trusted admin services."""

import hashlib
import hmac
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Generator, Iterator
from contextlib import closing
from heapq import nlargest
from itertools import islice
from pathlib import Path

from pydantic import Field, TypeAdapter
from pymongo.collection import Collection
from pymongo.database import Database

from core.accounts import Accounts
from core.agent_registry import Registry, WorkerBlocked
from core.approvals import (
    Approval,
    ApprovalView,
    approval_clock,
    approval_position,
    waiting_actions,
)
from core.browser_access import SiteApproval
from core.controller_config import (
    BrowserBinding,
    Config,
    ProjectTools,
    managed_projects_root,
)
from core.documents import Document, document, is_document, string_field
from core.emergency import (
    action_window,
    check_restore_files,
    private_state_dir,
    stop_jobs,
)
from core.google_drive import LEGACY_DRIVE_401, UNFINISHED_DELIVERIES, delivery_access
from core.history import BATCH, UsageHistoryPending
from core.identifiers import Name
from core.locks import ResourceBusy, locked
from core.model_manager import PROBE, ModelManager
from core.native_login import WorkerLoginRequired
from core.project_budget import ProjectBudget, ProjectLimits
from core.project_models import ProjectModels
from core.project_permissions import PermissionEdit, PermissionView, project_permissions
from core.project_products import ProjectProducts
from core.project_skills import Package, ProjectSkills
from core.project_workers import ProjectWorkers, worker_choices
from core.team_policy import Management, PolicyModel, TeamRequest, digest, safe_name
from tools.team import Arguments, execute
from workflows.collaboration import Collaboration
from workflows.plans import ProjectBinding, RequestContext
from workflows.publishing import Publishing

_PROJECT_TOOLS = TypeAdapter(ProjectTools)
_SITE_PROJECTIONS: dict[ApprovalView, dict[str, int]] = {
    "full": {"queue.site": 1},
    "count": {"queue.site.reference": 1},
    "summary": {
        "queue.site." + field: 1 for field in (
            "reference", "status", "action_hash", "capacity_full",
            "snapshot.origin", "snapshot.project", "snapshot.principal",
        )
    },
}
_STAGE_EVIDENCE = ("role", "worker_id", "engine", "model", "verdict")
_TASK_HISTORY = 250


def _task_summary(row: Document) -> Document:
    """Replace a run's stored request with the one line the console lists."""
    source = row.pop("team_request", None) or row.pop("input", None)
    legacy = row.pop("task", None)
    text = source.get("objective") if is_document(source) else legacy
    if isinstance(text, str):
        row["objective"] = text[:240]
    queue = row.get("queue")
    over = is_document(queue) and queue.get("state") == "done"
    if row.pop("decision", None) == "cancel_requested" and not over:
        row["cancel_requested"] = True
    return row


class Identity(PolicyModel):
    principal: Name
    projects: frozenset[Name] = frozenset()
    admin: bool = False
    service: bool = False


class Access(PolicyModel):
    tokens: dict[str, Identity]
    telegram: dict[str, Identity] = Field(default_factory=dict)
    bot_id: int | None = None

    def ordinary_users(self) -> dict[str, list[Identity]]:
        """Group registered logins by principal; privileged identities are not assignees."""
        identities = [*self.tokens.values(), *self.telegram.values()]
        privileged = {i.principal for i in identities if i.admin or i.service}
        users: dict[str, list[Identity]] = {}
        for identity in identities:
            if identity.principal not in privileged:
                users.setdefault(identity.principal, []).append(identity)
        return users

    def authenticate(self, token: str) -> Identity:
        sha = hashlib.sha256(token.encode()).hexdigest()
        for key, actor in self.tokens.items():
            if hmac.compare_digest(key, sha) and len(token) >= 32:
                return actor
        raise PermissionError("Authentication required")


def private_file(path: Path) -> bytes:
    if (
        path.resolve() != path
        or not path.is_file()
        or path.stat().st_uid != os.getuid()
        or path.stat().st_mode & 0o077
    ):
        raise ValueError("Expected private controller-owned file")
    return path.read_bytes()


def _new_project_directory(
    projects: Collection[Document], name: str, owner_key: str
) -> Path:
    root = managed_projects_root()
    if root.resolve() != root or (root.exists() and not root.is_dir()):
        raise ValueError("Project storage must use a real directory")
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022:
        raise ValueError("Project storage must be writable only by its owner")
    # The marker lets an interrupted creation resume before registration in MongoDB.
    for path in (root / name, root / f"{name}@{owner_key}"):
        if projects.find_one({"directory": str(path)}, {"_id": 1}) is not None:
            continue
        marker = path / ".aios-project"
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            if (
                path.is_dir()
                and not path.is_symlink()
                and path.stat().st_uid == os.getuid()
                and not path.stat().st_mode & 0o077
                and marker.is_file()
                and not marker.is_symlink()
                and marker.stat().st_size == len(owner_key)
                and marker.read_bytes() == owner_key.encode()
            ):
                return path
            continue
        _ = marker.write_bytes(owner_key.encode())
        return path
    raise ValueError("The project directory names are already in use")


def membership_access(principal: str, project: str, *, shared: bool = False, wait: bool = True):
    """Coordinate a membership, or the principal's complete project list (empty project)."""
    return locked(private_state_dir() / f"membership-{digest([principal, project])}.lock", shared=shared, wait=wait)


def _withdraw_work(
    db: Database[Document], principal: str, project: str, access: Access, *, wait: bool = True
) -> None:
    """Finish unstarted work; a running stage acknowledges cancellation itself."""
    scope: Document = {"principal_id": principal, "project_id": project}
    _ = db.studio_jobs.update_many(
        {**scope, "state": {"$nin": ["done", "cancelled", "failed", "inspect"]}},
        {"$set": {"stop": True, "withdrawn": True}},
    )
    _ = db.project_schedules.update_many(
        {**scope, "$or": [{"enabled": True}, {"paused_reason": "awaiting_topic"}]},
        {"$set": {"enabled": False, "next_at": None, "paused_reason": "access_revoked"}, "$unset": {"pending_at": ""}},
    )
    with locked(private_state_dir() / "team-admission.lock"):
        waiting = ["received", "waiting_worker", "waiting_master", "waiting_policy", "waiting_budget"]
        for row in db.team_requests.aggregate([
            {"$match": {**scope, "admitted": {"$in": [False, None]}, "status": {"$in": waiting}}},
            {"$lookup": {"from": "workflow_runs", "localField": "_id", "foreignField": "_id",
                         "pipeline": [{"$project": {"_id": 1}}], "as": "run"}},
            {"$match": {"run.0": {"$exists": False}}}, {"$project": {"_id": 1}},
        ]):
            _ = db.team_requests.update_one(
                {"_id": row["_id"]},
                {"$set": {"status": "cancelled", "closed_by": "membership_revoked"},
                 "$unset": {"planning": ""}},
            )
        # A claim moves queued to running atomically. Classify the row in the same update
        # so a claimant cannot slip between separate updates for the two states.
        running = {"$eq": ["$queue.state", "running"]}
        _ = db.workflow_runs.update_many(
            {**scope, "decision": {"$ne": "finished"},
             "queue.state": {"$in": ["running", "queued", "paused", "waiting_site", *waiting[1:]]}},
            [{"$set": {
                "decision": {"$cond": [running, "cancel_requested", "cancelled"]},
                "queue.state": {"$cond": [running, "running", "done"]},
                "queue.outcome": {"$cond": [running, "$queue.outcome", "cancelled"]},
                "closed_by": "membership_revoked",
            }}],
        )
        _ = db.workflow_runs.update_many(
            {**scope, "queue.site.status": {"$in": ["APPROVED", "WAITING_APPROVAL"]}},
            {"$set": {"queue.site.status": "INVALIDATED"}},
        )
    # An upload already at the provider finishes and records its receipt before withdrawal returns.
    with delivery_access(principal, project, shared=False, wait=wait):
        _ = db.workflow_runs.update_many(
            {**scope, "$or": [{"drive_delivery.state": {"$in": UNFINISHED_DELIVERIES}}, LEGACY_DRIVE_401]},
            {"$set": {"drive_delivery.state": "blocked", "drive_delivery.error": "Project membership revoked"}},
        )

    chats = [chat for chat, who in access.telegram.items() if chat.isdecimal() and who.principal == principal]
    _ = db.bot_preferences.update_many(
        {"_id": {"$in": [f"{access.bot_id}/{chat}" for chat in chats]}, "topic_edit.project": project},
        {"$unset": {"topic_edit": ""}},
    )
    _ = db.bot_commands.update_many(
        {"bot_id": access.bot_id, "principal": principal, "project": project,
         "$or": [{"turn": {"$exists": True}}, {"dialog_epoch": {"$exists": True}}]},
        {"$unset": {"turn": "", "offer": "", "approved_offer": "", "prompt": "", "upload": ""}},
    )
    _ = db.bot_jobs.update_many(
        {"project": project, "done": {"$ne": True}, "bot_id": access.bot_id, "$or": [
            {"principal": principal}, {"chat": {"$in": [int(chat) for chat in chats]}},
        ]},
        {"$set": {"done": True, "delivery_status": "MEMBERSHIP_REVOKED"}},
    )
    _ = db.bot_commands.update_many(
        {"bot_id": access.bot_id, "principal": principal,
         "$and": [
             {"$or": [{"reply_project": project},
                      {"reply_project": {"$exists": False}, "project": project,
                       "command": {"$nin": ["/help", "/start", "/skills", "/projects", "/use"]}},
                      {"command": "/use", "target": project}]},
             {"$or": [{"status": {"$in": ["STARTED", "INSTALL_QUEUED", "INSTALL_APPLYING", "MANAGE_QUEUED", "MANAGE_APPLYING", "DIALOG_QUEUED", "DIALOG_APPLYING"]}},
                      {"send_after": {"$exists": True}}]},
         ]},
        {"$set": {"status": "WITHDRAWN"}, "$unset": {"send_after": ""}},
    )


def finish_withdrawal(db: Database[Document], access: Access) -> None:
    """Complete an interrupted withdrawal (including withdrawals made by older controllers)."""
    pending: Document = {"assigned": False, "work_closed": {"$ne": True}}
    for row in db.project_assignments.find(pending):
        key = string_field(row, "_id")
        try:
            with membership_access(string_field(row, "principal"), string_field(row, "name"), wait=False):
                if db.project_assignments.find_one({**pending, "_id": key}, {"_id": 1}):
                    _withdraw_work(db, string_field(row, "principal"), string_field(row, "name"), access, wait=False)
                    _ = db.project_assignments.update_one({**pending, "_id": key}, {"$set": {"work_closed": True}})
                    return
        except ResourceBusy:
            continue


class Control:
    def __init__(
        self, db: Database[Document], cfg: Config, policy: Management, actor: Identity
    ):
        self.db: Database[Document] = db
        self.cfg: Config = cfg.model_copy(update={"principal_id": actor.principal})
        self.policy: Management = policy
        self.actor: Identity = actor

    def admin(self) -> None:
        if not self.actor.admin or self.actor.service:
            raise PermissionError("Administrator required")

    def human(self) -> None:
        if self.actor.service:
            raise PermissionError("Human operator required")

    def projects(self) -> list[str]:
        names = set(self.actor.projects & self.cfg.projects.keys())
        if self.actor.service:
            return sorted(names)
        if self.actor.admin:
            owners: dict[str, set[str]] = {}
            managed = {
                "$or": [
                    {"principal_id": self.actor.principal},
                    {"name": {"$in": list(self.actor.projects)}},
                ]
            }
            for row in self.db.control_projects.find(
                managed, {"name": 1, "principal_id": 1}
            ):
                owners.setdefault(string_field(row, "name"), set()).add(
                    string_field(row, "principal_id")
                )
            return sorted(
                names
                | {
                    name
                    for name, people in owners.items()
                    if name not in self.cfg.projects
                    and (len(people) == 1 or self.actor.principal in people)
                }
            )
        for grant in self.db.project_assignments.find(
            {"principal": self.actor.principal}
        ):
            name = string_field(grant, "name")
            if grant["assigned"] and (grant["owner"] is None) == (
                name in self.cfg.projects
            ):
                names.add(name)
            else:
                names.discard(name)
        return sorted(names)

    def _project_source(self, name: str) -> Document | None:
        """Resolve an accessible binding. None denotes a project in the deployment configuration."""
        if self.actor.service:
            if name in self.cfg.projects and name in self.actor.projects:
                return None
            raise PermissionError("Project unavailable")
        if self.actor.admin:
            if name in self.cfg.projects:
                if name in self.actor.projects:
                    return None
                raise PermissionError("Project unavailable")
            own = self.db.control_projects.find_one(
                {"name": name, "principal_id": self.actor.principal}
            )
            if own is not None:
                return own
            if name in self.actor.projects:
                matches = list(self.db.control_projects.find({"name": name}).limit(2))
                if len(matches) == 1:
                    return matches[0]
        else:
            grant = self.db.project_assignments.find_one(
                {"_id": digest([self.actor.principal, name])}
            )
            if name in self.cfg.projects:
                if (grant is None and name in self.actor.projects) or (
                    grant and grant["assigned"] and grant["owner"] is None
                ):
                    return None
            elif grant and grant["assigned"] and grant["owner"] is not None:
                row = self.db.control_projects.find_one(
                    {"name": name, "principal_id": grant["owner"]}
                )
                if row is not None:
                    return row
        raise PermissionError("Project unavailable")

    def members(self, project: str, access: Access) -> list[Document]:
        self.admin()
        source = self._project_source(safe_name(project))
        owner = source["principal_id"] if source else None
        grants = {
            string_field(row, "principal"): row
            for row in self.db.project_assignments.find({"name": project})
        }
        members: list[Document] = []
        for principal, logins in sorted(access.ordinary_users().items()):
            grant = grants.get(principal)
            assigned = (
                (grant["owner"] == owner and grant["assigned"])
                if grant
                else (
                    source is None
                    and any(project in login.projects for login in logins)
                )
            )
            members.append(
                {
                    "principal": principal,
                    "assigned": assigned,
                    "telegram_ids": sorted(
                        chat
                        for chat, login in access.telegram.items()
                        if login.principal == principal
                    ),
                }
            )
        return members

    @staticmethod
    def viewer_leases(principal: str, project: str) -> Path:
        return private_state_dir() / "viewer-leases" / digest([principal, project])

    def assign(
        self, project: str, principal: str, assigned: bool, access: Access,
        *, wait: bool = True,
    ) -> Document:
        """Change access. A nonblocking withdrawal may leave in-flight delivery cleanup to the orchestrator."""
        self.admin()
        logins = access.ordinary_users().get(principal)
        if not logins:
            raise ValueError("Choose a registered ordinary user")
        name = safe_name(project)
        receipt: Document = {
            "project": name,
            "principal": principal,
            "assigned": assigned,
        }
        key = digest([principal, name])
        # Serialize grant changes for this membership throughout withdrawal. Other
        # projects need the global lock only for the authorization change itself.
        with membership_access(principal, name, wait=wait):
            unfinished = (
                self.db.project_assignments.find_one(
                    {"_id": key, "assigned": False, "work_closed": {"$ne": True}}, {"owner": 1}
                )
                if assigned else None
            )
            if unfinished:
                with action_window():
                    source = self._project_source(name)
                    if unfinished["owner"] != (source["principal_id"] if source else None):
                        raise ValueError("This user has a different project with the same name")
                _withdraw_work(self.db, principal, name, access, wait=wait)
            # A list reply includes every currently visible project. Changes in
            # different projects can still proceed concurrently while no list is sent.
            with membership_access(principal, "", shared=True, wait=wait), action_window(), locked(private_state_dir() / "create-project.lock"):
                source = self._project_source(name)
                owner = source["principal_id"] if source else None
                previous = self.db.project_assignments.find_one({"_id": key})
                if (
                    not assigned
                    and previous is None
                    and (
                        source is not None
                        or all(name not in login.projects for login in logins)
                    )
                ):
                    return receipt
                # Task history is keyed by principal and project name. Keep that identity bound to one workspace.
                if (previous and previous["owner"] != owner) or (
                    source
                    and owner != principal
                    and self.db.control_projects.find_one(
                        {"name": name, "principal_id": principal}, {"_id": 1}
                    )
                ):
                    raise ValueError("This user has a different project with the same name")
                if not assigned:
                    for lease in self.viewer_leases(principal, name).glob("*.lease"):
                        lease.unlink(missing_ok=True)
                _ = self.db.project_assignments.update_one(
                    {"_id": key},
                    {
                        "$set": {
                            "principal": principal,
                            "name": name,
                            "owner": owner,
                            "assigned": assigned,
                            "work_closed": False,
                        }
                    },
                    upsert=True,
                )
            if not assigned:
                try:
                    _withdraw_work(self.db, principal, name, access, wait=wait)
                except ResourceBusy:
                    # The revoked grant is durable. The orchestrator finishes the
                    # withdrawal after the in-flight upload records its outcome.
                    receipt["cleanup_pending"] = True
                    return receipt
                _ = self.db.project_assignments.update_one({"_id": key}, {"$set": {"work_closed": True}})
        return receipt

    def create(self, name: str) -> Document:
        self.admin()
        name = safe_name(name)
        if name in self.cfg.projects:
            _ = self._project_source(name)
            return {"project_id": name}
        key = digest([self.actor.principal, name])
        with action_window(), locked(private_state_dir() / "create-project.lock"):
            try:
                existing = self._project_source(name)
            except PermissionError:
                existing = None
            if existing is not None:
                return (
                    {"project_id": name, "directory": existing["directory"]}
                    if "directory" in existing
                    else {"project_id": name}
                )
            base = _new_project_directory(self.db.control_projects, name, key)
            path = base / "workspace"
            artifacts = base / "artifacts"
            for directory in (path, artifacts):
                if directory.resolve() != directory:
                    raise ValueError("Project directories cannot be symbolic links")
                directory.mkdir(mode=0o700, exist_ok=True)
            git = path / ".git"
            if git.is_symlink() or (git.exists() and not git.is_dir()):
                raise ValueError("Expected a project-owned Git repository")
            if not git.exists():
                _ = subprocess.run(
                    ["git", "init", "-q", "-b", "main", str(path)], check=True
                )
            head = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--verify", "HEAD"],
                capture_output=True,
                check=False,
            )
            if head.returncode:
                _ = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(path),
                        "-c",
                        "user.name=Controller",
                        "-c",
                        "user.email=controller@localhost",
                        "commit",
                        "-q",
                        "--allow-empty",
                        "-m",
                        "Initialize project",
                    ],
                    check=True,
                )
            binding = {
                "project": str(path),
                "artifact_root": str(artifacts),
                "project_id": name,
                "worker_path": os.environ.get("AIOS_WORKER_PATH", os.environ["PATH"]),
            }
            _ = self.db.control_projects.update_one(
                {"_id": key},
                {
                    "$setOnInsert": {
                        "principal_id": self.actor.principal,
                        "name": name,
                        "directory": str(base),
                        "binding": binding,
                    }
                },
                upsert=True,
            )
        return {"project_id": name, "directory": str(base)}

    def config(self, project: str) -> Config:
        check_restore_files(self.db)
        name = safe_name(project)
        row = self._project_source(name)
        if row is None:
            return self.cfg
        binding = ProjectBinding.model_validate_json(json.dumps(row["binding"]))
        raw_tools = document(row.get("project_tools", {}))
        permission_roots = self.cfg.permission_roots
        if "directory" in row:
            directory = Path(string_field(row, "directory"))
            if (
                not directory.is_absolute()
                or directory.resolve() != directory
                or binding.project.resolve() != directory / "workspace"
                or binding.artifact_root is None
                or binding.artifact_root.resolve() != directory / "artifacts"
            ):
                raise ValueError("Invalid managed project directory")
            permission_roots = {**permission_roots, name: directory / "settings"}
            for key, value in raw_tools.items():
                settings = document(value)
                default = "browsers" if key.startswith("browser:") else "desktops"
                _ = settings.setdefault("root", str(directory / default))
                root = Path(string_field(settings, "root"))
                if root.resolve() != root or not root.is_relative_to(directory):
                    raise ValueError(
                        "Managed GUI data must be inside the project directory"
                    )
        tools = _PROJECT_TOOLS.validate_json(json.dumps(raw_tools))
        return self.cfg.model_copy(
            update={
                "projects": {**self.cfg.projects, name: binding},
                "project_tools": {**self.cfg.project_tools, name: tools},
                "permission_roots": permission_roots,
                "permission_scopes": {
                    **self.cfg.permission_scopes,
                    name: digest([string_field(row, "principal_id"), name]),
                },
            }
        )

    def skill_library(self, project: str) -> ProjectSkills:
        self.human()
        ctx = self.context(project)
        return ProjectSkills(ctx.project_id, ctx.project, ctx.artifact_root)

    def install_skill(self, project: str, package: Package) -> Document:
        with action_window(), locked(private_state_dir() / "create-project.lock"):
            return self.skill_library(project).install(package, self.actor.principal)

    def remove_skill(self, project: str, name: str) -> None:
        with action_window(), locked(private_state_dir() / "create-project.lock"):
            self.skill_library(project).remove(
                name, self.actor.principal, self.actor.admin
            )

    def products(self, project: str, edit: ProjectProducts | None = None) -> ProjectProducts:
        self.human()
        with membership_access(self.actor.principal, project, shared=True):
            cfg = self.config(project)
            key = ProjectWorkers.key(project, cfg.context(project, "products").project)
            if edit is None:
                return ProjectProducts.load(self.db, key)
            self.admin()
            if any(p.browser and p.browser not in cfg.project_tools.get(project, {}) for p in edit.products):
                raise ValueError("Product references an unavailable project browser")
            roster = ProjectWorkers.load(self.db, project, cfg.context(project, "products").project)
            for product in edit.products:
                if staff := product.editorial:
                    if staff.review_rounds and staff.review_rounds > cfg.article_review_limits.get(key, self.policy.max_rounds):
                        raise ValueError("长文审核轮数超过此工作区的部署上限。")
                    checker = self.policy.agents.get(staff.fact_checker)
                    check_roles = {"operator", "researcher"}
                    if checker and checker.engine == "gemini":
                        binding = cfg.project_tools.get(project, {}).get(product.browser or "")
                        if (staff.post_format != "x_with_source" or "public" not in checker.data_classes
                                or not roster.allows_model(staff.fact_checker, checker)
                                or not isinstance(binding, BrowserBinding) or binding.persistent or binding.display is not None):
                            raise ValueError("Text review needs public linked posts and a disposable headless browser")
                        check_roles = {"researcher"}
                    duties = [(staff.writer, {"operator"}), (staff.fact_checker, check_roles)]
                    if staff.required_polish and staff.required_polish.rewrite_worker:
                        duties.append((staff.required_polish.rewrite_worker, {"reviewer"}))
                    if scout := staff.post_research:
                        reader = self.policy.agents.get(scout.worker)
                        binding = cfg.project_tools.get(project, {}).get(product.browser or "")
                        if (not reader or reader.engine != "gemini" or "public" not in reader.data_classes
                                or not roster.allows_model(scout.worker, reader)
                                or not isinstance(binding, BrowserBinding) or binding.persistent or binding.display is not None):
                            raise ValueError("Post research requires a public Gemini reader and a disposable headless browser")
                        duties.append((scout.worker, {"researcher"}))
                    if staff.designer:
                        duties.append((staff.designer, {"architect"}))
                    for name, required in duties:
                        agent = self.policy.agents.get(name)
                        if not agent or not agent.enabled or not roster.includes(name) or not required.issubset(agent.roles):
                            raise ValueError("Editorial worker lacks a required project role: " + name)
            with action_window(), locked(private_state_dir() / ("topic-series-" + key + ".lock")):
                fields = edit.model_dump(mode="json")
                if "topic_series" in edit.model_fields_set:
                    fields["topic_series"] = list(edit.topic_series) if edit.topic_series is not None else None
                    if edit.topic_series is not None and self.db.project_schedules.find_one(
                        {"workspace": key, "spec.topic": {"$type": "string"}, "name": {"$nin": list(edit.topic_series)}}, {"_id": 1}
                    ):
                        raise ValueError("Remove existing topic schedules before excluding their names")
                _ = self.db.project_briefs.update_one({"_id": key}, {"$set": fields}, upsert=True)
            return ProjectProducts.load(self.db, key)

    def workers(self, project: str, edit: ProjectWorkers | None = None) -> Document:
        self.admin()
        ctx = self.context(project)
        if edit is None:
            edit = ProjectWorkers.load(self.db, project, ctx.project)
        else:
            edit.save(self.db, project, ctx.project, self.policy)
        return {
            **edit.model_dump(),
            "available": [
                {
                    "id": name,
                    "engine": agent.engine,
                    "roles": sorted(agent.roles),
                    **worker_choices(agent),
                }
                for name, agent in self.policy.agents.items()
                if agent.enabled
            ],
        }

    def planning_policy(self, project: str, edit: ProjectModels | None = None) -> Document:
        self.admin()
        ctx = self.context(project)
        key = ProjectWorkers.key(project, ctx.project)
        if edit is not None:
            edit.save(self.db, key, self.policy)
        settings = edit if edit is not None else ProjectModels.load(self.db, key)
        manager = ModelManager(self.db, self.policy)
        return {
            "settings": settings.model_dump(mode="json"),
            "available": [
                {"id": name, "model": manager.profile(name).model,
                 "slot": slot, "classes": sorted(self.policy.profiles[name].classes)}
                for slot, name in (("primary", self.policy.primary), ("fallback", self.policy.approved_fallback))
                if name and self.policy.profiles[name].enabled
            ],
        }

    def inventory(self, project: str) -> list[Document]:
        ctx = self.context(project)
        roster = ProjectWorkers.load(self.db, project, ctx.project)
        return Registry(self.db, self.policy, ctx.worker_path, roster=roster).inventory(
            "internal"
        )

    def permissions(
        self, project: str, edit: PermissionEdit | None = None
    ) -> PermissionView:
        self.admin()
        config = self.config(project)
        return project_permissions(
            config.permission_root(project), config.permission_project(project), config.gui_permissions(project), edit
        )

    def context(self, project: str, request: str = "control") -> RequestContext:
        return self.config(project).context(project, request)

    def limits(self, project: str, policy: ProjectLimits | None = None) -> Document:
        self.admin()
        cfg = self.config(project)
        ctx = cfg.context(project, "limits")
        budget = ProjectBudget(self.db, project, ctx.project, ctx.artifact_root)
        if policy is None:
            return budget.status()
        paths: list[Path] = []
        for key, resource in cfg.project_tools.get(project, {}).items():
            kind, _, name = key.partition(":")
            paths.append(
                resource.root / (name if kind == "browser" else "display-" + name)
            )
        return budget.configure(policy, tuple(paths))

    def scope(self, project: str) -> Document:
        ctx = self.context(project)
        return {"principal_id": ctx.principal_id, "project_id": ctx.project_id}

    def team(self, project: str, request: str) -> Collaboration:
        cfg = self.config(project)
        return Collaboration(
            self.db, cfg.context(project, request), self.policy, cfg.timeout
        )

    def refresh_browser_workers(self, project: str, request: str, task: TeamRequest) -> None:
        worker = task.assignments.get("operator")
        if not worker or task.data_class != "public" or len(task.resources) != 1:
            return
        cfg = self.config(project)
        key = task.resources[0]
        browser = cfg.project_tools.get(project, {}).get(key)
        if not isinstance(browser, BrowserBinding) or browser.persistent or browser.schedule_probe is None:
            return
        team = self.team(project, request)
        team.budget.model_policy().check_data(task.data_class)
        tool = cfg.tool_servers()[project][key]
        operators = [worker]
        if (task.mode == "editorial" and (checker := task.assignments.get("researcher"))
                and not ((agent := self.policy.agents.get(checker)) and agent.engine == "gemini")):
            operators.append(checker)
        for worker in operators:
            team.registry.ensure_browser(
                worker, key, tool, team.ctx.artifact_root, cfg.timeout, resource_root=cfg.resource_root,
            )

    def submit(
        self, project: str, request: str, task: TeamRequest, *, planned: bool = False,
        telegram_chat: int | None = None, retry_planning: bool = False, dispatching: bool = False,
        schedule_workspace: str | None = None, schedule_day: str | None = None, schedule_product: str | None = None,
    ) -> Document:
        # Register the request while membership is stable. Remote model calls run after release.
        with locked(private_state_dir() / "create-project.lock", shared=True):
            config = self.config(project)
            ctx = config.context(project, request)
            if schedule_workspace is not None and ProjectWorkers.key(project, ctx.project) != schedule_workspace:
                raise PermissionError("Scheduled workspace changed")
            team = Collaboration(self.db, ctx, self.policy, config.timeout)
            kind = task.task_kind()
            if not task.resources and kind in ("browser", "desktop"):
                matches = [
                    k for k in config.project_tools.get(project, {})
                    if k.startswith(kind + ":")
                ]
                if len(matches) == 1:
                    task = task.model_copy(update={"resources": tuple(matches)})
            task = team.intent(task, schedule_workspace=schedule_workspace, schedule_day=schedule_day, schedule_product=schedule_product,
                               article_review_limits=config.article_review_limits)
            if schedule_workspace is not None:
                return team.status()
            if telegram_chat is not None:
                if not self.db.workflow_runs.find_one(team.scope, {"_id": 1}):
                    condition: Document = {**team.scope, "status": {"$ne": "cancelled"}}
                    condition["planning.state"] = (
                        {"$nin": ["queued", "running"]} if retry_planning else {"$exists": False}
                    )
                    _ = self.db.team_requests.update_one(
                        condition,
                        {"$set": {"planning": {"state": "queued", "attempts": 0, "next": time.time(),
                                               "chat": telegram_chat}}},
                    )
                return team.status()
            if self.db.workflow_runs.find_one(team.scope, {"_id": 1}) and not planned:
                return team.status()
            intake = self.db.team_requests.find_one(team.scope, {"status": 1, "planning.state": 1}) or {}
            if intake.get("status") == "cancelled" or (
                not planned and not dispatching and document(intake.get("planning", {})).get("state") in ("queued", "running")
            ):
                return team.status()
        if task.mode == "editorial" and not (planned or dispatching):
            try:
                self.refresh_browser_workers(project, request, task)
            except WorkerLoginRequired as exc:
                return team.waiting("waiting_worker", login=exc)
            except (ResourceBusy, WorkerBlocked):
                return team.waiting("waiting_worker")
        if not planned and self.policy.primary:
            from tools.hermes_team import plan_with_hermes

            # The isolated management MCP reopens these exact request and actor bindings.
            with tempfile.TemporaryDirectory(dir=private_state_dir()) as folder:
                root = Path(folder)
                for name, payload in (
                    ("controller", config.model_dump_json()),
                    ("policy", self.policy.model_dump_json()),
                    ("task", task.model_dump_json()),
                ):
                    _ = (root / name).write_text(payload)
                return plan_with_hermes(
                    team, task, root / "controller", root / "policy", root / "task"
                )
        return team.submit(task, config.tool_servers().get(project, {}))

    def tasks(self, project: str, *, summary: bool = False) -> list[Document]:
        """Every task still open and the latest that are over, each in its newest state."""
        return self.task_list(project, summary=summary)[0]

    def task_list(
        self, project: str, *, summary: bool = False
    ) -> tuple[list[Document], dict[str, int]]:
        """The tasks, and the number listed of each kind of history that holds more.

        History is finished `runs` and `requests` cancelled before planning.
        """
        scope = self.scope(project)
        fields: Document = {
            "_id": 1,
            "request_id": 1,
            "queue.state": 1,
            "queue.outcome": 1,
            "mode": 1,
            "kind": 1,
        }
        pending: Document = {"_id": 1, "request_id": 1, "status": 1}
        if summary:
            # The console shows what each task is for. Chat replies stay compact.
            fields.update(
                {
                    "team_request.objective": 1,
                    "task": 1,
                    "queue.created": 1,
                    "decision": 1,
                }
            )
            pending["input.objective"] = 1

        def requests(status: object, limit: int) -> list[Document]:
            match: Document = {**scope, "status": status}
            tail: list[Document] = [
                # The crash window between inserting a run and marking its intake
                # affects only unmarked requests. Old admitted history is indexed out.
                {
                    "$lookup": {
                        "from": "workflow_runs",
                        "localField": "_id",
                        "foreignField": "_id",
                        "pipeline": [{"$project": {"_id": 1}}],
                        "as": "run",
                    }
                },
                {"$match": {"run.0": {"$exists": False}}},
                *([{"$limit": limit}] if limit else []),
                {"$project": pending},
            ]
            rows = list(
                self.db.team_requests.aggregate(
                    [
                        {"$match": {**match, "admitted": False}},
                        {"$sort": {"received_at": -1, "storage_order": -1}},
                        *tail,
                    ]
                )
            )
            legacy = {**match, "admitted": {"$exists": False}}
            if not limit or len(rows) < limit:
                # Until maintenance backfills older requests, use the project's
                # index, bounded run-ID pages and MongoDB's original insertion order.
                def unadmitted() -> Iterator[tuple[int, Document]]:
                    with self.db.team_requests.find(
                        legacy, pending, show_record_id=True
                    ) as cursor:
                        while batch := list(islice(cursor, BATCH)):
                            run_ids = {
                                r["_id"]
                                for r in self.db.workflow_runs.find(
                                    {"_id": {"$in": [item["_id"] for item in batch]}},
                                    {"_id": 1},
                                )
                            }
                            for item in batch:
                                if item["_id"] not in run_ids:
                                    yield int(str(item.pop("$recordId", 0))), item

                old = (
                    nlargest(limit - len(rows), unadmitted(), key=lambda pair: pair[0])
                    if limit
                    else sorted(unadmitted(), key=lambda pair: pair[0], reverse=True)
                )
                rows.extend(item for _, item in old)
            return rows[:limit] if limit else rows

        def runs(state: Document, limit: int) -> list[Document]:
            found = self.db.workflow_runs.find({**scope, "queue.state": state}, fields)
            # MongoDB reads a limit of zero as no limit.
            return list(found.sort("queue.created", -1).limit(limit))

        # A task only moves forward: request, run, finished. Read in that order, one that moves
        # between two reads turns up again in its newer state and is never missed.
        waiting = requests({"$ne": "cancelled"}, 0)
        dropped = requests("cancelled", _TASK_HISTORY + 1)
        active = runs({"$nin": ["done", None]}, 0)
        finished = runs({"$in": ["done", None]}, _TASK_HISTORY + 1)
        # One row past the history shows that older ones exist. It is not listed itself.
        older = {
            kind: _TASK_HISTORY
            for kind, found in (("runs", finished), ("requests", dropped))
            if len(found) > _TASK_HISTORY
        }
        del dropped[_TASK_HISTORY:], finished[_TASK_HISTORY:]
        newest = {row["_id"]: row for row in (*waiting, *dropped, *active, *finished)}
        rows = [
            row
            for row in (*active, *finished, *waiting, *dropped)
            if newest[row["_id"]] is row
        ]
        return [_task_summary(row) for row in rows] if summary else rows, older

    def task_count(self, project: str) -> int:
        scope = self.scope(project)
        empty: Document = {}
        # Admission moves a request into workflow_runs under this same lock.
        with locked(private_state_dir() / "team-admission.lock", shared=True):
            pending = next(
                self.db.team_requests.aggregate(
                    [
                        {"$match": {**scope, "admitted": {"$in": [False, None]}}},
                        {
                            "$lookup": {
                                "from": "workflow_runs",
                                "localField": "_id",
                                "foreignField": "_id",
                                "pipeline": [{"$project": {"_id": 1}}],
                                "as": "run",
                            }
                        },
                        {"$match": {"run.0": {"$exists": False}}},
                        {"$count": "n"},
                    ]
                ),
                empty,
            )
            return self.db.workflow_runs.count_documents(scope) + int(
                str(pending.get("n", 0))
            )

    def _model_sources(self, project: str) -> tuple[Document, Document, Document]:
        ctx = self.context(project)
        budget = ProjectBudget(self.db, project, ctx.project, ctx.artifact_root)
        scope = {"principal_id": ctx.principal_id, "project_id": ctx.project_id}
        return (
            {"budget": budget.key},
            {**scope, "selection_reason": {"$ne": PROBE}},
            {**scope, "selection_reason": PROBE, "budget": {"$type": "null"}},
        )

    def model_calls(self, project: str) -> Document:
        return {"$or": list(self._model_sources(project))}

    def model_call_pipeline(
        self, project: str, *, recent: int | None = None
    ) -> list[Document]:
        scope = self.scope(project)
        if self.db.model_usage.find_one(
            {"selection_reason": PROBE, "budget": {"$exists": False}}, {"_id": 1}
        ):
            raise UsageHistoryPending("Historical usage attribution is being upgraded")
        charged, ordinary, uncharged_probe = self._model_sources(project)
        latest: list[Document] = (
            [{"$sort": {"started": -1, "_id": -1}}, {"$limit": recent}]
            if recent
            else []
        )
        # A detail page stops at its limit on each index. Summaries use a single
        # match so the server can stream the matching documents into its $group.
        direct: list[Document] = [
            {"$match": {"$or": [charged, ordinary, uncharged_probe]}}
        ]
        if recent:
            scoped = {
                **scope,
                "budget": {"$ne": charged["budget"]},
                "$or": [ordinary, uncharged_probe],
            }
            direct = [
                {"$match": charged},
                *latest,
                {
                    "$unionWith": {
                        "coll": "model_usage",
                        "pipeline": [{"$match": scoped}, *latest],
                    }
                },
            ]
        legacy_match: Document = {
            "principal_id": {"$exists": False},
            "selection_reason": {"$ne": PROBE},
            "scope_checked": {"$ne": True},
        }
        if not self.db.model_usage.find_one(legacy_match, {"_id": 1}):
            return [*direct, *latest]
        legacy: list[Document] = [{"$match": legacy_match}]
        for collection in ("team_requests", "workflow_runs"):
            legacy.append(
                {
                    "$lookup": {
                        "from": collection,
                        "localField": "run_id",
                        "foreignField": "_id",
                        "pipeline": [{"$match": scope}, {"$project": {"_id": 1}}],
                        "as": collection,
                    }
                }
            )
        legacy.extend(
            [
                {
                    "$match": {
                        "$or": [
                            {"team_requests.0": {"$exists": True}},
                            {"workflow_runs.0": {"$exists": True}},
                        ]
                    }
                },
                {"$unset": ["team_requests", "workflow_runs"]},
            ]
        )
        return [
            *direct,
            {"$unionWith": {"coll": "model_usage", "pipeline": [*legacy, *latest]}},
            *latest,
        ]

    def usage(self, project: str) -> Document:
        """Planning-model calls and worker stages across the whole project."""
        none: Document = {}
        totals = next(
            self.db.model_usage.aggregate(
                [
                    *self.model_call_pipeline(project),
                    {
                        "$group": {
                            "_id": None,
                            "calls": {"$sum": 1},
                            "tokens": {"$sum": "$tokens"},
                            # A call that reported no count is unknown usage, not zero.
                            "unreported": {
                                "$sum": {
                                    "$cond": [
                                        {"$eq": [{"$ifNull": ["$tokens", None]}, None]},
                                        1,
                                        0,
                                    ]
                                }
                            },
                        }
                    },
                ]
            ),
            none,
        )
        return {
            **{key: totals.get(key, 0) for key in ("calls", "tokens", "unreported")},
            "stages": self.db.executions.count_documents(self.scope(project)),
        }

    def stages(self, project: str, run: str) -> list[Document]:
        """Stage progress of one task. Worker output is served only as a verified result."""
        owned = self.db.workflow_runs.find_one(
            {**self.scope(project), "_id": run}, {"_id": 1}
        )
        if owned is None:
            return []
        items: list[Document] = []
        for row in (
            self.db.executions.find(
                {"run_id": run},
                {
                    "_id": 0,
                    "stage": 1,
                    "state": 1,
                    "attempt": 1,
                    "result.status": 1,
                    **{"evidence." + key: 1 for key in _STAGE_EVIDENCE},
                },
            )
            .sort("$natural", 1)
            .limit(200)
        ):
            item: Document = {
                key: row[key] for key in ("stage", "state", "attempt") if key in row
            }
            evidence = row.get("evidence")
            if is_document(evidence):
                item.update({k: evidence[k] for k in _STAGE_EVIDENCE if k in evidence})
            result = row.get("result")
            if is_document(result) and "status" in result:
                item["outcome"] = result["status"]
            items.append(item)
        return items

    def retry_post(self, project: str, run: str, slot: str, command_id: str) -> str:
        self.human()
        with membership_access(self.actor.principal, project, shared=True):
            row = self.db.workflow_runs.find_one({**self.scope(project), "_id": run, "kind": "team"}, {"request_id": 1})
            if not row:
                raise ValueError("Task unavailable")
            request = string_field(row, "request_id")
            team = self.team(project, request)
            if team.ctx.run_id != run:
                raise PermissionError("Task binding changed")
            team.retry_post(slot, command_id)
            return request

    def task(
        self, project: str, run: str, command: str, *, telegram_chat: int | None = None
    ) -> Document:
        scope = self.scope(project)
        row = self.db.workflow_runs.find_one({**scope, "_id": run})
        if row is None:
            pending = self.db.team_requests.find_one({**scope, "_id": run})
            if not pending:
                raise ValueError("Task unavailable")
            request = string_field(pending, "request_id")
            team = self.team(project, request)
            if command == "cancel" and team.cancel_pending():
                return team.status()
            if command in ("status", "result") or pending.get("status") == "cancelled":
                return team.status()
            if command in ("run", "resume"):
                return self.submit(
                    project, request, TeamRequest.from_record(pending["input"]),
                    telegram_chat=telegram_chat, retry_planning=True,
                )
            row = self.db.workflow_runs.find_one({**scope, "_id": run})
            if row is None:
                raise ValueError("Task unavailable")
        request = string_field(row, "request_id")
        cfg = self.config(project)
        if telegram_chat is not None and command == "resume":
            from workflows.scheduling import Scheduler

            scheduler = Scheduler(self.db, capacity=cfg.capacity, ttl=cfg.lease_seconds, resource_root=cfg.resource_root)
            return {"run_id": run, "status": scheduler.control(cfg.context(project, request), "resume")}
        if row.get("kind") == "team":
            args = Arguments(project=project, request=request, command=command)
            status = execute(self.db, cfg, self.policy, args)
        else:
            from tools.local_tasks import Arguments as LocalArguments
            from tools.local_tasks import execute as local

            status = local(
                self.db,
                cfg,
                LocalArguments(project=project, run_id=run, action=command),
            )
        # A running stage is only asked to stop. Say so until it has, for either kind of task
        # and on every device.
        if self.db.workflow_runs.find_one(
            {
                **scope,
                "_id": run,
                "decision": "cancel_requested",
                "queue.state": {"$ne": "done"},
            },
            {"_id": 1},
        ):
            status["cancel_requested"] = True
        return status

    def _site_approval_scope(self, project: str) -> Document:
        self.human()
        scope = self.scope(project)
        # Administrators can review site tickets from a user's private project
        # without receiving access to that project's workspace or credentials.
        return {} if self.actor.admin else scope

    def _site_config(self, row: Document) -> Config:
        # A cross-project moderator may act on this exact request only.
        project = string_field(row, "project_id")
        workspace = string_field(document(row["queue_binding"]), "project")
        static = self.cfg.projects.get(project)
        if static is not None and str(static.project) == workspace:
            return self.cfg
        registered = self.db.control_projects.find_one({"name": project, "binding.project": workspace})
        if registered is None:
            raise ValueError("Website request workspace is unavailable")
        owner = Identity(principal=string_field(registered, "principal_id"), admin=True)
        cfg = Control(self.db, self.cfg, self.policy, owner).config(project)
        if str(cfg.projects[project].project) != workspace:
            raise ValueError("Website request workspace changed")
        return cfg

    def approval(self, project: str, ref: str) -> Approval | SiteApproval:
        kind, _, key = ref.partition(":")
        if kind == "site":
            site = self.db.workflow_runs.find_one(
                {
                    **self._site_approval_scope(project),
                    "queue.site.reference": ref,
                    "queue.state": "waiting_site",
                },
                {"queue.site": 1, "queue_binding.project": 1, "project_id": 1},
            )
            if site is None:
                raise ValueError("Website approval unavailable")
            return SiteApproval(self.db, site, self.actor.principal, lambda: self._site_config(site))
        rows = self.db.platform_actions if kind == "platform" else self.db.approvals
        ctx = self.context(project)
        row = rows.find_one(
            {
                "principal_id": ctx.principal_id,
                "project_id": ctx.project_id,
                "_id": safe_name(key),
            },
            {"request_id": 1},
        )
        if row is None:
            raise ValueError("Approval unavailable")
        return Approval(
            self.db,
            ctx.model_copy(
                update={"request_id": safe_name(string_field(row, "request_id"))}
            ),
            self.policy,
            ref,
        )

    def pending_page(
        self,
        project: str,
        *,
        after: str | None = None,
        limit: int = 100,
        summary: bool = False,
    ) -> tuple[list[Document], str | None]:
        if not 1 <= limit <= 100:
            raise ValueError("Approval page size must be between 1 and 100")
        with closing(
            self.pending_entries(project, after, "summary" if summary else "full")
        ) as entries:
            page = list(islice(entries, limit + 1))
        next_cursor = page[limit - 1][1] if len(page) > limit else None
        return [item for item, _ in page[:limit]], next_cursor

    def pending_count(self, project: str) -> Document:
        with closing(self.pending_entries(project, None, "count")) as entries:
            count = sum(1 for _ in islice(entries, 101))
        return {"count": min(count, 100), "has_more": count > 100}

    def pending_entries(
        self,
        project: str,
        after: str | None,
        view: ApprovalView = "full",
    ) -> Generator[tuple[Document, str], None, None]:
        ctx = self.context(project)
        ctx.validate_paths()
        first, reference, expiry = (
            approval_position(after) if after is not None else ("task", "", None)
        )
        now = approval_clock(self.db)
        kinds = ("task", "platform", "site")
        for kind in kinds[kinds.index(first) :]:
            if kind == "site":
                if self.actor.service:
                    break
                query: Document = {
                    **self._site_approval_scope(project),
                    "queue.state": "waiting_site",
                    "queue.site.status": "WAITING_APPROVAL",
                    "decision": {"$exists": False},
                }
                if first == kind and after is not None:
                    query["queue.site.reference"] = {"$gt": reference}
                with (
                    self.db.workflow_runs.find(query, _SITE_PROJECTIONS[view])
                    .sort("queue.site.reference", 1)
                    .batch_size(16) as rows
                ):
                    for row in rows:
                        site = SiteApproval(self.db, row, self.actor.principal).show()
                        yield site, string_field(site, "reference")
            else:
                yield from waiting_actions(
                    self.db,
                    ctx,
                    kind,
                    now,
                    reference,
                    expiry if first == kind else None,
                    view,
                )

    def pending(self, project: str) -> list[Document]:
        return self.pending_page(project)[0]

    def publishing(self, project: str, request: str = "control") -> Publishing:
        return Publishing(
            Accounts(self.db, self.context(project, request), self.policy)
        )

    def events(
        self, project: str, run: str | None = None, *, offset: int = 0, limit: int = 100
    ) -> list[Document]:
        scope = self.scope(project)
        if run is not None:
            scope["run_id"] = run
        if offset < 0 or not 1 <= limit <= 500:
            raise ValueError("Invalid event page")
        # Each source reads its newest indexed rows before merging the pages on the server.
        sort = {"created_at": -1, "storage_order": -1, "source": -1, "_id": -1}
        query: list[Document] = []
        for collection, fields in (
            ("executions", ["run_id", "stage", "state"]),
            ("account_audit_logs", ["run_id", "account_id", "operation", "result"]),
            ("platform_actions", ["run_id", "reference", "status"]),
            ("approvals", ["run_id", "reference", "status"]),
        ):
            branch: list[Document] = [
                {"$match": scope},
                {"$sort": {"created_at": -1, "storage_order": -1, "_id": -1}},
                {"$limit": offset + limit},
                {
                    "$project": {
                        **{k: 1 for k in (*fields, "created_at", "storage_order")},
                        "source": {"$literal": collection},
                    }
                },
            ]
            if query:
                query.append({"$unionWith": {"coll": collection, "pipeline": branch}})
            else:
                query.extend(branch)
        query.extend(
            [
                {"$sort": sort},
                {"$skip": offset},
                {"$limit": limit},
                {"$unset": ["_id", "storage_order"]},
            ]
        )
        return list(self.db.executions.aggregate(query, allowDiskUse=True))

    def stop(self) -> Document:
        self.admin()
        stop_jobs(self.db)
        from core.controller_config import DesktopBinding
        from tools.computer_use.policy import Policy

        for bindings in self.cfg.project_tools.values():
            for item in bindings.values():
                if isinstance(item, DesktopBinding):
                    display = next(k for k, v in bindings.items() if v is item)
                    gate = Policy(item.root, int(display.split(":")[1]))
                    gate.change_mode("idle", end_takeover=True)
        return {"stopped": True}
