"""Retry verified final document delivery independently of worker execution."""

import hashlib
import re
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
from pydantic import TypeAdapter
from pymongo.database import Database

from core.attachments import attachment_bytes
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
from core.project_products import scheduled_filename, source_note
from core.team_policy import Management, TeamRequest, digest
from workflows.collaboration import Collaboration
from workflows.deliverables import final_documents
from workflows.editorial import article, article_extras, article_filenames
from workflows.verification import RecoveryError
from workflows.workspace_delivery import save_copy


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
            if delivery.get("workspace_copy") is True:
                delivery["workspace_files"] = []
                delivery["workspace_error"] = None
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
                    if delivery.get("review_each_post") is True:
                        files = deliver_posts(team, project, binding, delivery)
                    elif document(current["queue"])["outcome"] == "changes_required":
                        files = archive_rejection(team, project, binding, delivery)
                    else:
                        result = team.result()
                        bodies = final_documents(team.ws.root, result, requested)
                        # The designer receipt separately binds images to the reviewed article.
                        originals = set(bodies) - set(document(result.get("editorial_artwork", {})))
                        validate_originals(originals, delivery)
                        if delivery.get("article_title_filenames") is True:
                            with tempfile.TemporaryDirectory(dir=team.ws.root) as staging:
                                exports = article_exports(team.ws.root, originals, bodies, delivery, Path(staging))
                                files = transfer(team, project, binding, delivery, exports)
                        else:
                            files = transfer(team, project, binding, delivery, bodies) if bodies else []
                    outcome = {
                        "state": "uploaded" if files else "no_documents",
                        "files": files,
                    }
                    if delivery.get("workspace_copy") is True:
                        outcome.update(workspace_files=delivery["workspace_files"], workspace_error=delivery["workspace_error"])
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


def article_exports(root: Path, originals: set[str], bodies: dict[str, tuple[Path, str]],
                    delivery: Document, staging: Path) -> dict[str, tuple[Path, str]]:
    texts: dict[str, str] = {}
    for name in originals:
        path, sha = bodies[name]
        data = attachment_bytes(root, str(path.relative_to(root)), 120_000)
        if hashlib.sha256(data).hexdigest() != sha:
            raise RecoveryError("Article changed after review")
        texts[name] = data.decode()
    aliases = article_filenames(texts)
    exports = {aliases[n]: item for n, item in bodies.items()}
    if delivery.get("article_bundle") is True:
        if "delivery_subfolder" not in delivery:
            stem, _ = article(texts)
            title = aliases[stem + ".md"].removesuffix(".md")
            delivery["delivery_subfolder"] = title if title != "退稿" else "Article - " + title
        for filename, data in article_extras(texts).items():
            path = staging / filename
            _ = path.write_bytes(data)
            exports[filename] = (path, hashlib.sha256(data).hexdigest())
    return exports


def _copy(team: Collaboration, delivery: Document, name: str, path: Path, sha: str, rejected: bool) -> None:
    if delivery.get("workspace_copy") is not True:
        return
    try:
        dest = save_copy(team.ctx.project, delivery, name, path, sha, rejected=rejected)
        delivery["workspace_files"] = [*TypeAdapter(list[str]).validate_python(delivery.get("workspace_files", [])), dest]
    except (OSError, ValueError, subprocess.SubprocessError):
        # Don't repeat a successful external write because a local path is unavailable.
        delivery["workspace_error"] = "工作区副本未全部保存，请检查交付目录、Git 忽略规则和磁盘空间。"


def deliver_posts(team: Collaboration, project: DriveProject, binding: FolderBinding, delivery: Document) -> list[Document]:
    result = team.result()
    reviews = TypeAdapter(list[Document]).validate_python(result["post_reviews"])
    grant = OAuthGrant.model_validate_json(project.vault(binding.connection).for_handler().get_secret_value())
    previous = {string_field(f, "slot"): f for f in TypeAdapter(list[Document]).validate_python(delivery.get("files", []))}
    with httpx.Client(timeout=60) as client, tempfile.TemporaryDirectory(dir=team.ws.root) as staging:
        drive = Drive(client, grant.access(client))
        day = project.delivery_folder(drive, binding.folder, delivery)
        slots = [string_field(p, "slot") for p in reviews] + ["sources"]
        ids: Document = document(delivery.get("post_ids", {}))
        if not ids:
            ids = {slot: ident for slot, ident in zip(slots, drive.allocate(len(slots)), strict=True)}
            if not team.db.workflow_runs.update_one({**team.scope, "drive_delivery.post_ids": {"$exists": False}},
                    {"$set": {"drive_delivery.post_ids": ids}}).matched_count:
                raise RecoveryError("Post ID allocation changed")
        if set(ids) != set(slots):
            raise RecoveryError("Post ID allocation differs from the batch")
        files: list[Document] = []
        def put(slot: str, folder: str, name: str, body: bytes) -> None:
            ident = string_field(ids, slot)
            path = Path(staging) / slot
            _ = path.write_bytes(body)
            sha = hashlib.sha256(body).hexdigest()
            item: Document = {"slot": slot, "folder": folder, "name": name, "sha256": sha, "url": "https://drive.google.com/open?id=" + ident}
            if prior := previous.get(slot):
                if prior != item:
                    drive.replace_markdown(ident, folder, name, path, sha, prior)
            else:
                drive.upload(ident, folder, name, path, sha)
            _copy(team, delivery, name, path, sha, folder != day)
            files.append(item)
        index_name = str(delivery.get("source_index_name", "热点与来源.md"))
        notes = ["# " + Path(index_name).stem]
        if isinstance(coverage := result.get("source_coverage"),str):
            notes.append(coverage)
        rejected_folder = ""
        for post in reviews:
            slot, title = string_field(post, "slot"), string_field(post, "title")
            passed = post["verdict"] == "pass"
            reason = string_field(post, "reason")
            state = "通过" if passed else "审核失败"
            notes.append(f"## {slot} · {title} · {state}\n\n" + string_field(post, "sources"))
            if not passed:
                notes[-1] += "\n\n退稿原因：" + reason
                if delivery.get("archive_rejected") is not True:
                    continue
                rejected_folder = rejected_folder or project.rejected_folder(drive, day)
            stem = re.sub(r"[^\w-]+", "-", title).strip("-")[:65] or "短帖"
            name = ("" if passed else "审核失败-") + slot + "-" + stem + ".md"
            relative = "deliverables/" + string_field(post, "draft") + "/" + string_field(post, "filename")
            body = attachment_bytes(team.ws.root, relative, 120_000)
            if hashlib.sha256(body).hexdigest() != post["sha256"]:
                raise RecoveryError("Post changed after review")
            if not passed:
                body = ("# 审核失败 · " + title + "\n\n退稿原因：" + reason + "\n\n---\n\n").encode() + body
            put(slot, day if passed else rejected_folder, name, body)
            notes[-1] += "\n\n[" + ("打开短帖" if passed else "查看退稿及原因") + "](" + string_field(files[-1], "url") + ")"
        put("sources", day, index_name, ("\n\n".join(notes) + "\n").encode())
        return files


def archive_rejection(
    team: Collaboration, project: DriveProject, binding: FolderBinding, delivery: Document
) -> list[Document]:
    originals, reason = team.rejected_edition()
    gap_only = len(originals) == 1 and all(map(source_note, originals))
    contract = delivery
    if gap_only and "product_files" in delivery:
        names = TypeAdapter(list[str]).validate_python(delivery["product_files"])
        contract = {**delivery, "product_files": [name for name in names if source_note(name)]}
    validate_originals(set(originals), contract)
    aliases = article_filenames(originals) if not gap_only and delivery.get("article_title_filenames") is True else {}
    # A retry of an older, partially uploaded batch must reuse its original names and parents.
    split = "ids" not in delivery or delivery.get("split_rejection") is True
    rejected_names: set[str] = set()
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
            keep_at_date = split and source_note(name) and not gap_only
            export = aliases.get(name, name)
            filename = export if keep_at_date else "审核失败-" + export
            if split and not keep_at_date:
                rejected_names.add(filename)
            marked[filename] = (
                path,
                hashlib.sha256(body).hexdigest(),
            )
        return transfer(team, project, binding, delivery, marked, rejected_names=rejected_names if split else None)


def transfer(
    team: Collaboration,
    project: DriveProject,
    binding: FolderBinding,
    delivery: Document,
    bodies: dict[str, tuple[Path, str]],
    *,
    rejected_names: set[str] | None = None,
) -> list[Document]:
    grant = OAuthGrant.model_validate_json(
        project.vault(binding.connection).for_handler().get_secret_value()
    )
    with httpx.Client(timeout=60) as client:
        drive = Drive(client, grant.access(client))
        folder = project.delivery_folder(drive, binding.folder, delivery)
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
                        **({"drive_delivery.split_rejection": True} if rejected_names is not None else {}),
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
        rejected_folder = project.rejected_folder(drive, folder) if rejected_names else folder
        links = [
            f"[{name}](https://drive.google.com/open?id={drive_id(string_field(ids, name))})"
            for name in sorted(rejected_names or ())
        ]
        files: list[Document] = []
        for name, (path, sha256) in bodies.items():
            ident = drive_id(string_field(ids, name))
            is_rejection = rejected_names is not None and name in rejected_names
            if links and not is_rejection:
                # Only staged rejection notes reach this branch. Keep the verified original on disk.
                content = path.read_bytes() + ("\n\n最终退稿：\n\n" + "\n".join(links) + "\n").encode()
                _ = path.write_bytes(content)
                sha256 = hashlib.sha256(content).hexdigest()
            drive.upload(ident, rejected_folder if is_rejection else folder, name, path, sha256)
            _copy(team, delivery, name, path, sha256, is_rejection)
            files.append(
                {"name": name, "url": "https://drive.google.com/open?id=" + ident}
            )
        return files
