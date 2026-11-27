"""Human decisions and single-use claims for exact, request-scoped actions."""

import base64
import hashlib
import os
import secrets
import stat
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, JsonValue, TypeAdapter
from pymongo import ReturnDocument
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.documents import Document, document, string_field
from core.emergency import action_window
from core.identifiers import Name
from core.team_policy import Management, PolicyModel, digest
from workflows.plans import RequestContext

# Leave room in MongoDB's single-document limit for the snapshot and decision.
MEDIA_BYTES = 8 * 1024 * 1024
ACTION_BYTES = 1024 * 1024


class PublishDraft(PolicyModel):
    operation: Literal["publish"]
    task_id: Name
    account_id: Name
    external_user_id: Name
    draft_id: Name
    draft_version: Annotated[int, Field(strict=True, ge=1)]
    text: Annotated[str, Field(max_length=65536)]
    media: Annotated[list[str], Field(max_length=16)] = Field(default_factory=list)


class TaskAction(PolicyModel):
    operation: Name
    task_id: Name
    parameters: dict[Name, JsonValue]


def _media_bytes(root: Path, reference: str, limit: int) -> bytes:
    path = Path(reference)
    if (
        path.is_absolute()
        or path == Path()
        or ".." in path.parts
        or str(path) != reference
    ):
        raise ValueError("Expected a project-relative attachment path")
    # Open each component relative to its pinned parent, even if a worker renames it.
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent = os.open(root, directory)
        _ = stack.callback(os.close, parent)
        for part in path.parts[:-1]:
            parent = os.open(part, directory, dir_fd=parent)
            _ = stack.callback(os.close, parent)
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent
        )
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Expected a regular attachment file")
            data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Combined attachments exceed 8 MiB")
    return data


class Approval:
    def __init__(
        self,
        db: Database[Document],
        ctx: RequestContext,
        policy: Management,
        reference: str,
    ):
        kind, sep, key = reference.partition(":")
        if not sep or kind not in ("task", "platform"):
            raise ValueError("Expected task:<id> or platform:<id>")
        ctx.validate_paths()
        self.ctx: RequestContext = ctx
        self.db: Database[Document] = db
        self.platform: bool = kind == "platform"
        self.rows: Collection[Document] = (
            db.platform_actions if self.platform else db.approvals
        )
        self.scope: Document = {
            "_id": TypeAdapter(Name).validate_python(key),
            "principal_id": ctx.principal_id,
            "project_id": ctx.project_id,
            "request_id": ctx.request_id,
            "run_id": ctx.run_id,
            "binding_hash": digest(ctx.model_dump(mode="json")),
        }
        self.policy: Document = {
            "policy_version": policy.version,
            "policy_hash": policy.fingerprint(),
        }
        self.reference: str = reference

    def _check_run(self) -> None:
        if (
            self.db.workflow_runs.find_one(
                {
                    "_id": self.ctx.run_id,
                    "kind": "team",
                    "queue_binding": self.ctx.model_dump(mode="json"),
                },
                {"_id": 1},
            )
            is None
        ):
            raise ValueError("No admitted team run for this request")

    def _freeze(self, raw: bytes) -> tuple[Document, list[bytes]]:
        if len(raw) > ACTION_BYTES:
            raise ValueError("Action JSON exceeds 1 MiB")
        if not self.platform:
            task = TaskAction.model_validate_json(raw)
            if task.operation == "publish":
                raise ValueError("Publishing requires a platform action")
            return task.model_dump(mode="json"), []
        draft = PublishDraft.model_validate_json(raw)
        if not draft.text.strip() and not draft.media:
            raise ValueError("A publication needs text or attachments")
        if len(set(draft.media)) != len(draft.media):
            raise ValueError("Duplicate attachment")
        available = MEDIA_BYTES
        media: list[Document] = []
        blobs: list[bytes] = []
        for ref in draft.media:
            blob = _media_bytes(self.ctx.project, ref, available)
            available -= len(blob)
            blobs.append(blob)
            media.append(
                {
                    "path": ref,
                    "size": len(blob),
                    "sha256": hashlib.sha256(blob).hexdigest(),
                }
            )
        return {**draft.model_dump(exclude={"media"}), "media": media}, blobs

    def snapshot(self, raw: bytes) -> Document:
        return self._freeze(raw)[0]

    def _hash(self, snapshot: Document, ttl: int) -> str:
        return digest(
            [self.reference, self.scope, self.policy, "operator", ttl, snapshot]
        )

    def _expire(self, where: Document) -> None:
        _ = self.rows.update_many(
            {
                **where,
                "status": {"$in": ["WAITING_APPROVAL", "APPROVED"]},
                "$expr": {"$lte": ["$expires_at", "$$NOW"]},
            },
            {"$set": {"status": "EXPIRED", "active": False}},
        )

    @action_window()
    def request(self, raw: bytes, ttl: int) -> Document:
        self._check_run()
        if not 1 <= ttl <= 86400:
            raise ValueError("Approval lifetime must be 1 to 86400 seconds")
        snapshot, blobs = self._freeze(raw)
        action_hash = self._hash(snapshot, ttl)
        if self.platform:
            lineage: Document = {
                "principal_id": self.ctx.principal_id,
                "project_id": self.ctx.project_id,
                "snapshot.draft_id": snapshot["draft_id"],
            }
            _ = self.rows.create_index(
                [(key, 1) for key in lineage],
                unique=True,
                partialFilterExpression={"active": True},
            )
            self._expire(lineage)
        # Evaluate both the deadline and subsequent transitions on the database clock.
        now = TypeAdapter(datetime).validate_python(
            document(self.db.command("hello"))["localTime"], strict=True
        )
        row: Document = {
            **self.scope,
            **self.policy,
            "reference": self.reference,
            "role": "operator",
            "snapshot": snapshot,
            "action_hash": action_hash,
            "media_bytes": blobs,
            "ttl_seconds": ttl,
            "expires_at": now + timedelta(seconds=ttl),
            "status": "WAITING_APPROVAL",
            "active": True,
        }
        try:
            _ = self.rows.insert_one(row)
        except DuplicateKeyError:
            if (
                self.rows.find_one(
                    {**self.scope, "action_hash": action_hash}, {"_id": 1}
                )
                is None
            ):
                raise ValueError(
                    "Conflicting action or an active version of this draft"
                ) from None
        return self.show()

    def show(self) -> Document:
        self._expire(self.scope)
        row = self.rows.find_one(
            self.scope,
            {"media_bytes": 0, "nonce": 0, "binding_hash": 0, "_id": 0, "active": 0},
        )
        if row is None:
            raise ValueError("Approval unavailable for this request")
        return {
            k: v.replace(tzinfo=timezone.utc).isoformat()
            if isinstance(v, datetime)
            else v
            for k, v in row.items()
        }

    def attachment(self, index: int) -> Document:
        if not self.platform or index < 0:
            raise ValueError("Invalid attachment index")
        row = self.rows.find_one(self.scope, {"media_bytes": {"$slice": [index, 1]}})
        data = (
            TypeAdapter(list[bytes]).validate_python(row["media_bytes"], strict=True)
            if row
            else []
        )
        if not data:
            raise ValueError("Attachment unavailable")
        return {
            "reference": self.reference,
            "index": index,
            "sha256": hashlib.sha256(data[0]).hexdigest(),
            "base64": base64.b64encode(data[0]).decode("ascii"),
        }

    def _transition(
        self, conditions: Document, fields: Document, when: str
    ) -> Document:
        result = self.rows.find_one_and_update(
            {
                **self.scope,
                **conditions,
                "$expr": {"$gt": ["$expires_at", "$$NOW"]},
            },
            {"$set": fields, "$currentDate": {when: True}},
            return_document=ReturnDocument.AFTER,
            projection={
                "status": 1,
                "_id": 0,
                "action_hash": 1,
                "snapshot": 1,
                "reference": 1,
            },
        )
        if result is None:
            state = self.show()["status"]
            raise ValueError(f"Approval transition refused (current state {state})")
        return result

    def decide(
        self, command: Literal["approve", "reject", "invalidate"], expected_hash: str
    ) -> Document:
        conditions: Document = {
            "status": "WAITING_APPROVAL",
            "action_hash": expected_hash,
        }
        if command == "approve":
            with action_window():
                return self._transition(
                    {**conditions, **self.policy},
                    {
                        "status": "APPROVED",
                        "approved_by": self.ctx.principal_id,
                        "approved_hash": expected_hash,
                        "nonce": secrets.token_urlsafe(32),
                    },
                    "approved_at",
                )
        if command == "invalidate":
            conditions["status"] = {"$in": ["APPROVED", "WAITING_APPROVAL"]}
        return self._transition(
            conditions,
            {
                "status": "REJECTED" if command == "reject" else "INVALIDATED",
                "active": False,
                "closed_by": self.ctx.principal_id,
            },
            "closed_at",
        )

    @action_window()
    def claim(self, raw: bytes) -> Document:
        self._check_run()
        snapshot, _ = self._freeze(raw)
        row = self.rows.find_one(
            {**self.scope, **self.policy, "status": "APPROVED"},
            {"nonce": 1, "ttl_seconds": 1},
        )
        if row is None:
            raise ValueError(f"Claim refused (current state {self.show()['status']})")
        ttl = TypeAdapter(int).validate_python(row["ttl_seconds"], strict=True)
        action_hash = self._hash(snapshot, ttl)
        return self._transition(
            {
                **self.policy,
                "status": "APPROVED",
                "action_hash": action_hash,
                "approved_hash": action_hash,
                "approved_by": self.ctx.principal_id,
                "nonce": string_field(row, "nonce"),
                "consumed_at": {"$exists": False},
            },
            {"status": "EXECUTING"},
            "consumed_at",
        )
