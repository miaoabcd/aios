"""Retry verified final document delivery independently of worker execution."""

import hashlib
import tempfile
import time
from pathlib import Path

import httpx
from pydantic import TypeAdapter
from pymongo.database import Database

from core.controller_config import Config
from core.documents import Document, document, string_field
from core.emergency import EmergencyStop, action_window, private_state_dir
from core.google_drive import (
    REJECTED_ARCHIVE,
    AuthorizationExpired,
    Drive,
    DriveError,
    DrivePermissionDenied,
    DriveProject,
    FolderBinding,
    OAuthGrant,
    delivery_access,
    drive_id,
)
from core.locks import ResourceBusy, locked
from core.project_products import scheduled_filename
from core.team_policy import Management, TeamRequest, digest
from workflows.collaboration import Collaboration
from workflows.deliverables import final_documents
from workflows.verification import RecoveryError


def due_deliveries() -> Document:
    return {
        "kind": "team",
        "queue.state": "done",
        "$or": [{"queue.outcome": "completed"}, REJECTED_ARCHIVE],
        "drive_delivery.state": {"$in": ["pending", "retry"]},
        "drive_delivery.next": {"$lte": time.time()},
    }


def validate_originals(names: set[str], delivery: Document) -> None:
    if "product_files" in delivery and names != set(
        TypeAdapter(list[str]).validate_python(delivery["product_files"])
    ):
        raise RecoveryError("Final files do not match the commissioned project product")
    if "scheduled_filenames" in delivery:
        patterns = TypeAdapter(list[str]).validate_python(
            delivery["scheduled_filenames"]
        )
        if not all(scheduled_filename(name, patterns) for name in names):
            raise RecoveryError("File outside the scheduled project product")


def deliver_next(db: Database[Document], cfg: Config, project_id: str) -> bool:
    pending = {
        **due_deliveries(),
        "project_id": project_id,
        "principal_id": cfg.principal_id,
    }
    row = db.workflow_runs.find_one(
        pending, {"request_id": 1}, sort=[("drive_delivery.next", 1)]
    )
    if not row:
        return False
    ctx = cfg.context(project_id, string_field(row, "request_id"))
    if ctx.run_id != row["_id"]:
        raise RecoveryError("Invalid delivery run binding")
    project = DriveProject(db, project_id, ctx.project)
    try:
        with (
            locked(private_state_dir() / (ctx.run_id + ".drive.lock"), wait=False),
            action_window(),
            delivery_access(cfg.principal_id, project_id, shared=True),
            project.lock(),
        ):
            current = db.workflow_runs.find_one({"_id": ctx.run_id, **pending})
            if not current or db.project_assignments.find_one(
                {"_id": digest([cfg.principal_id, project_id]), "assigned": False},
                {"_id": 1},
            ):
                return False
            delivery = document(current["drive_delivery"])
            outcome: Document
            try:
                binding = FolderBinding.model_validate(delivery["binding"])
                requested = TeamRequest.from_record(
                    current["team_request"]
                ).deliverable_kind
                if requested == "none":
                    outcome = {"state": "no_documents", "files": []}
                elif project.binding() != binding:
                    outcome = {"state": "disconnected"}
                else:
                    team = Collaboration(
                        db,
                        ctx,
                        Management.model_validate(current["policy_snapshot"]),
                        cfg.timeout,
                    )
                    if document(current["queue"])["outcome"] == "changes_required":
                        files = archive_rejection(team, project, binding, delivery)
                    else:
                        result = team.result()
                        bodies = final_documents(team.ws.root, result, requested)
                        # The designer receipt separately binds images to the reviewed article.
                        validate_originals(
                            set(bodies)
                            - set(document(result.get("editorial_artwork", {}))),
                            delivery,
                        )
                        files = (
                            transfer(team, project, binding, delivery, bodies)
                            if bodies
                            else []
                        )
                    outcome = {
                        "state": "uploaded" if files else "no_documents",
                        "files": files,
                    }
            except EmergencyStop:
                raise
            except AuthorizationExpired as exc:
                outcome = {"state": "needs_authorization", "error": str(exc)}
            except DrivePermissionDenied as exc:
                outcome = {"state": "needs_permission", "error": str(exc)}
            except (DriveError, httpx.HTTPError) as exc:
                tries = int(str(delivery.get("attempts", 0))) + 1
                retry = isinstance(exc, httpx.HTTPError) or exc.retry
                outcome = {
                    "state": "retry" if retry else "blocked",
                    "attempts": tries,
                    "error": str(exc)
                    if isinstance(exc, DriveError)
                    else "Google Drive connection interrupted",
                    "next": time.time() + min(3600, 5 << min(tries, 10)),
                }
            except (OSError, ValueError, TypeError, KeyError, RecoveryError) as exc:
                outcome = {
                    "state": "blocked",
                    "error": str(exc)
                    if isinstance(exc, RecoveryError)
                    else "Cannot verify the task documents or read the project credential",
                }
            fields = {"drive_delivery." + key: value for key, value in outcome.items()}
            update: Document = {"$set": fields}
            if "error" not in outcome:
                update["$unset"] = {"drive_delivery.error": ""}
            _ = db.workflow_runs.update_one({"_id": ctx.run_id, **pending}, update)
            return True
    except (ResourceBusy, EmergencyStop):
        return False


def archive_rejection(
    team: Collaboration, project: DriveProject, binding: FolderBinding, delivery: Document
) -> list[Document]:
    originals, reason = team.rejected_edition()
    validate_originals(set(originals), delivery)
    with tempfile.TemporaryDirectory(dir=team.ws.root) as staging:
        marked: dict[str, tuple[Path, str]] = {}
        header = (
            "# 审核失败 · 未获准发布\n\n"
            + "退稿原因（最终审核意见）\n\n"
            + "\n".join("> " + line for line in reason.splitlines())
            + f"\n\n任务 ID：{team.ctx.run_id}\n\n---\n\n"
        )
        for name, original in originals.items():
            body = (header + original).encode("utf-8")
            path = Path(staging) / name
            _ = path.write_bytes(body)
            marked["审核失败-" + name] = (
                path,
                hashlib.sha256(body).hexdigest(),
            )
        return transfer(team, project, binding, delivery, marked)


def transfer(
    team: Collaboration,
    project: DriveProject,
    binding: FolderBinding,
    delivery: Document,
    bodies: dict[str, tuple[Path, str]],
) -> list[Document]:
    grant = OAuthGrant.model_validate_json(
        project.vault(binding.connection).for_handler().get_secret_value()
    )
    with httpx.Client(timeout=60) as client:
        drive = Drive(client, grant.access(client))
        folder = (
            project.day_folder(drive, binding.folder, string_field(delivery, "day"))
            if "day" in delivery
            else binding.folder
        )
        # Commit the provider IDs before the first external write. Store names as values to support dots in filenames.
        if "ids" in delivery:
            entries = TypeAdapter(list[Document]).validate_python(delivery["ids"])
            ids: Document = {
                string_field(e, "name"): string_field(e, "id") for e in entries
            }
        else:
            ids = dict(zip(bodies, drive.allocate(len(bodies)), strict=True))
            if not team.db.workflow_runs.update_one(
                {
                    **team.scope,
                    "drive_delivery.binding": binding.model_dump(),
                    "drive_delivery.ids": {"$exists": False},
                },
                {
                    "$set": {
                        "drive_delivery.ids": [
                            {"name": n, "id": v} for n, v in ids.items()
                        ]
                    }
                },
            ).matched_count:
                raise RecoveryError("Drive allocation changed before delivery")
        if set(ids) != set(bodies):
            raise RecoveryError(
                "Drive allocation differs from the verified deliverables"
            )
        files: list[Document] = []
        for name, (path, sha256) in bodies.items():
            ident = drive_id(string_field(ids, name))
            drive.upload(ident, folder, name, path, sha256)
            files.append(
                {"name": name, "url": "https://drive.google.com/open?id=" + ident}
            )
        return files
