"""First-visit approvals for an exact project browser and public HTTPS origin."""

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pymongo.database import Database

from core.controller_config import BrowserBinding, Config
from core.documents import Document, document, load_document, string_field
from core.emergency import EmergencyStop, action_window
from core.locks import ResourceBusy
from core.project_permissions import (
    SiteCapacity,
    browser_scope,
    grant_requested_site,
    https_origin,
    project_permissions,
)
from core.team_policy import digest
from workflows.plans import RequestContext


class WaitingSite(Exception):
    def __init__(self, details: Document):
        super().__init__("Waiting for website approval")
        self.details: Document = details


class SitePermissionsBusy(ResourceBusy):
    def __init__(self):
        super().__init__("项目浏览器权限正在使用。请在当前会话结束后再批准原申请。")


def requested_site(
    audits: dict[str, Path], ctx: RequestContext, stage: str, attempt: int
) -> Document | None:
    for name, path in audits.items():
        if not name.startswith("browser-") or not path.is_file():
            continue
        for line in path.read_bytes().splitlines():
            entry = load_document(line)
            if entry.get("operation") != "browser_site_requested":
                continue
            origin = https_origin(string_field(entry, "origin"))
            snapshot: Document = {
                "operation": "allow_browser_origin",
                "project": ctx.project_id,
                "resource": name.replace("browser-", "browser:", 1),
                "browser_scope": string_field(entry, "browser_scope"),
                "origin": origin,
                "principal": ctx.principal_id,
                "run_id": ctx.run_id,
                "stage": stage,
                "attempt": attempt,
            }
            if entry.get("at_capacity") is True:
                snapshot["at_capacity"] = True
            fingerprint = digest(snapshot)
            return {
                "reference": "site:" + fingerprint,
                "action_hash": fingerprint,
                "status": "WAITING_APPROVAL",
                "snapshot": snapshot,
            }
    return None


class SiteApproval:
    def __init__(self, db: Database[Document], row: Document, actor: str, config: Callable[[], Config] | None = None):
        self.config: Callable[[], Config] | None = config
        self.db: Database[Document] = db
        self.details: Document = document(document(row["queue"])["site"])
        self.scope: Document = {
            "_id": row["_id"],
            "queue.site.reference": self.details["reference"],
        }
        self.actor: str = actor

    def show(self) -> Document:
        return self.details

    def attachment(self, _index: int) -> Document:
        raise ValueError("Website approvals have no attachments")

    @action_window()
    def decide(
        self, command: Literal["approve", "reject", "invalidate"], expected_hash: str
    ) -> Document:
        if command == "invalidate":
            raise ValueError("Remove granted websites in project permissions")
        status = "APPROVED" if command == "approve" else "REJECTED"
        condition = {
            **self.scope,
            "queue.state": "waiting_site",
            "decision": {"$exists": False},
            "queue.site.status": "WAITING_APPROVAL",
            "queue.site.action_hash": expected_hash,
        }
        fields: Document = {
            "queue.site.status": status,
            "queue.site.decided_by": self.actor,
            "queue.site.decided_at": datetime.now(timezone.utc).isoformat(),
        }
        if command == "reject":
            fields.update(
                {
                    "queue.state": "done",
                    "queue.outcome": "site_access_rejected",
                    "decision": "site_access_rejected",
                }
            )

        def record() -> None:
            if not self.db.workflow_runs.update_one(
                condition, {"$set": fields}
            ).matched_count:
                raise ValueError(
                    "Website approval is no longer pending or the snapshot changed"
                )

        if command == "approve":
            if self.config is None:
                raise ValueError("Browser configuration unavailable")
            cfg = self.config()
            snapshot = document(self.details["snapshot"])
            project, key = (
                string_field(snapshot, "project"),
                string_field(snapshot, "resource"),
            )
            resource = cfg.project_tools.get(project, {}).get(key)
            namespace = cfg.permission_project(project)
            if not isinstance(resource, BrowserBinding) or snapshot[
                "browser_scope"
            ] != browser_scope(namespace, key, resource.root):
                raise ValueError("Website approval binding changed")
            try:
                granted = grant_requested_site(
                    cfg.permission_root(project),
                    namespace,
                    cfg.gui_permissions(project),
                    key,
                    string_field(snapshot, "origin"),
                    string_field(self.details, "reference"),
                    record,
                )
            except ResourceBusy as exc:
                raise SitePermissionsBusy() from exc
            if not granted:
                raise ValueError("Website grant has been revoked")
        else:
            record()
        return {**self.details, "status": status, "decided_by": self.actor}


def resume_site_requests(db: Database[Document], config: Config, project: str) -> None:
    scope: Document = {"principal_id": config.principal_id, "project_id": project}
    # A decision accepted before cancellation still grants the project permission.
    # Cancellation itself must never requeue a task.
    eligible = {
        "$or": [
            {
                "queue.state": "waiting_site",
                "queue.site.status": "WAITING_APPROVAL",
                "decision": {"$exists": False},
            },
            {"queue.site.status": "APPROVED"},
        ]
    }
    for row in db.workflow_runs.find(
        {**scope, **eligible}, {"queue": 1, "decision": 1, "queue_binding.project": 1}
    ):
        queue = document(row["queue"])
        site = document(queue["site"])
        snapshot = document(site["snapshot"])
        key = string_field(snapshot, "resource")
        origin = string_field(snapshot, "origin")
        ref = string_field(site, "reference")
        namespace = config.permission_project(project)
        resource = config.project_tools.get(project, {}).get(key)
        waiting = queue["state"] == "waiting_site" and "decision" not in row
        condition: Document = {
            **scope,
            "_id": row["_id"],
            "queue.state": queue["state"],
            "queue.site.reference": ref,
            "queue.site.status": site["status"],
            "queue.pause": queue.get("pause"),
        }
        if waiting:
            condition["decision"] = {"$exists": False}
        grant_status = "GRANTED"
        if (
            not isinstance(resource, BrowserBinding)
            or document(row["queue_binding"]).get("project")
            != str(config.projects[project].project)
            or snapshot["browser_scope"] != browser_scope(namespace, key, resource.root)
        ):
            grant_status = "UNAVAILABLE"
        else:
            defaults = config.gui_permissions(project)
            try:
                if site["status"] == "APPROVED":
                    if not grant_requested_site(
                        config.permission_root(project), namespace, defaults, key, origin, ref
                    ):
                        grant_status = "REVOKED"
                else:
                    view = project_permissions(
                        config.permission_root(project), namespace, defaults, None
                    )
                    sites = view.permissions.browsers[key]
                    if origin not in sites.origins and not sites.public_web:
                        continue
            except (ResourceBusy, EmergencyStop):
                continue
            except SiteCapacity:
                # Older approvals may still await their first permission-file write.
                if waiting:
                    _ = db.workflow_runs.update_one(condition, {"$set": {"queue.site.status": "WAITING_APPROVAL", "queue.site.capacity_full": True}})
                else:
                    _ = db.workflow_runs.update_one(condition, {"$set": {"queue.site.status": "CAPACITY_FULL"}})
                continue
            except ValueError:
                # The resource may have changed since review.
                grant_status = "UNAVAILABLE"

        fields: Document = {"queue.site.status": grant_status}
        if waiting:
            if grant_status == "GRANTED":
                fields["queue.state"] = "paused" if queue.get("pause") else "queued"
                fields["queue.outcome"] = fields["queue.state"]
            else:
                outcome = "site_access_" + grant_status.lower()
                fields.update(
                    {
                        "queue.state": "done",
                        "decision": outcome,
                        "queue.outcome": outcome,
                    }
                )
        _ = db.workflow_runs.update_one(condition, {"$set": fields})
