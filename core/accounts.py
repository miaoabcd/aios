"""Controller-owned account policies and single-host leases with monotonic fences."""

import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import Field, TypeAdapter, model_validator
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.agent_registry import Registry
from core.documents import Document, document
from core.emergency import check_running, private_state_dir
from core.identifiers import Name
from core.locks import locked
from core.team_policy import DataClass, Management, PolicyModel, Role, digest, safe_name
from workflows.plans import RequestContext

Operation = Literal["read", "draft", "publish"]


class Persona(PolicyModel):
    id: Name
    language: Name
    topics: list[str]
    style: list[str]
    cite_sources: bool = True
    max_posts_per_day: Annotated[int, Field(ge=1, le=100)] = 3


class AccountSpec(PolicyModel):
    id: Name
    platform: Literal["generic_api", "generic_website", "x"]
    origin: str
    external_user_id: Name
    credential_ref: Name | None = None
    oauth_client_id: str | None = None
    redirect_uri: str | None = None
    key_version: Annotated[int, Field(ge=1)] = 1
    policy_version: Name
    grants: dict[Role, list[Operation]]
    persona: Persona | None = None
    identity_path: str = "/me"
    read_path: str = "/resource"
    login_path: str = "/login"
    identity_selector: str = "[data-account-id]"
    read_selector: str = "main"

    @model_validator(mode="after")
    def valid(self):
        u = urlsplit(self.origin)
        local = u.hostname in {"127.0.0.1", "::1"} and u.scheme == "http"
        if (
            not u.hostname
            or u.username is not None
            or u.password is not None
            or u.path
            or u.query
            or u.fragment
            or (not local and u.scheme != "https")
        ):
            raise ValueError("Configure a single HTTPS origin or loopback fixture")
        if self.platform == "x" and not local and self.origin != "https://api.x.com":
            raise ValueError("X credentials require the official API origin")
        if self.platform != "generic_website" and not self.credential_ref:
            raise ValueError("API accounts require a vault reference")
        if bool(self.oauth_client_id) != bool(self.redirect_uri):
            raise ValueError("OAuth needs both a client ID and registered callback")
        if self.redirect_uri:
            callback = urlsplit(self.redirect_uri)
            if (
                self.platform != "x"
                or not callback.hostname
                or callback.username
                or callback.password
                or callback.query
                or callback.fragment
                or callback.path != "/oauth/callback"
                or (
                    callback.scheme != "https"
                    and not (
                        callback.scheme == "http"
                        and callback.hostname in ("127.0.0.1", "::1")
                    )
                )
            ):
                raise ValueError("Invalid OAuth callback")
        for path in (self.identity_path, self.read_path, self.login_path):
            if (
                not path.startswith("/")
                or path.startswith("//")
                or "\\" in path
                or urlsplit(path).netloc
                or any(ord(c) < 32 for c in path)
            ):
                raise ValueError("Expected an origin-relative endpoint")
        for role, ops in self.grants.items():
            if "publish" in ops and (
                self.platform != "x" or role != "operator" or not self.persona
            ):
                raise ValueError("Publishing requires an X operator and a persona")
        return self


class Accounts:
    def __init__(self, db: Database[Document], ctx: RequestContext, policy: Management):
        self.db: Database[Document] = db
        self.ctx: RequestContext = ctx
        self.policy: Management = policy
        self.scope: Document = {
            "project_id": ctx.project_id,
            "principal_id": ctx.principal_id,
        }

    def audit(self, account: str, operation: str, result: str) -> None:
        _ = self.db.account_audit_logs.insert_one(
            {
                **self.scope,
                "account_id": account,
                "run_id": self.ctx.run_id,
                "operation": operation,
                "result": result,
                "created_at": time.time(),
            }
        )

    def register(self, spec: AccountSpec) -> Document:
        check_running()
        _ = self.db.accounts.create_index(
            [("platform", 1), ("origin", 1), ("external_user_id", 1)], unique=True
        )
        _ = self.db.platform_actions.create_index(
            [("snapshot.account_id", 1), ("external_post_id", 1)],
            unique=True,
            partialFilterExpression={"external_post_id": {"$type": "string"}},
        )
        row: Document = {
            **self.scope,
            "_id": spec.id,
            "platform": spec.platform,
            "origin": spec.origin,
            "external_user_id": spec.external_user_id,
            "spec": spec.model_dump(mode="json"),
            "status": "WAITING_AUTH",
        }
        try:
            _ = self.db.accounts.insert_one(row)
        except DuplicateKeyError:
            if not self.db.accounts.find_one(
                {**self.scope, "_id": spec.id, "spec": row["spec"]}
            ):
                raise ValueError(
                    "Account or external identity already registered"
                ) from None
        key = binding_hash(spec)
        _ = self.db.account_permissions.update_one(
            {"_id": key},
            {
                "$setOnInsert": {
                    **self.scope,
                    "account_id": spec.id,
                    "grants": spec.grants,
                    "version": spec.policy_version,
                }
            },
            upsert=True,
        )
        if spec.persona:
            _ = self.db.personas.update_one(
                {"_id": key},
                {
                    "$setOnInsert": {
                        **self.scope,
                        "account_id": spec.id,
                        **spec.persona.model_dump(),
                    }
                },
                upsert=True,
            )
        return self.info(spec.id)

    def record(self, account: str) -> Document:
        row = self.db.accounts.find_one({**self.scope, "_id": safe_name(account)})
        if row is None:
            raise ValueError("Account unavailable")
        return row

    def info(self, account: str) -> Document:
        row = self.record(account)
        spec = AccountSpec.model_validate(row["spec"])
        return {
            "account_id": spec.id,
            "external_user_id": spec.external_user_id,
            "platform": spec.platform,
            "origin": spec.origin,
            "status": row["status"],
            "handle": row.get("handle"),
            "policy_version": spec.policy_version,
            "grants": spec.grants,
            "persona": spec.persona.model_dump() if spec.persona else None,
        }

    def authorize(self, spec: AccountSpec, identity: str, handle: str) -> Document:
        check_running()
        registry = Registry(self.db, self.policy, self.ctx.worker_path)
        if identity != spec.external_user_id or not any(
            registry.eligible(name, role, "internal")
            for role in spec.grants
            for name in self.policy.agents
        ):
            raise ValueError("Identity or verified worker capability unavailable")
        changed = self.db.accounts.update_one(
            {
                **self.scope,
                "_id": spec.id,
                "spec": spec.model_dump(mode="json"),
                "status": {"$in": ["WAITING_AUTH", "ACTIVE"]},
            },
            {"$set": {"status": "ACTIVE", "handle": handle}},
        )
        if not changed.matched_count:
            raise ValueError("Account registration changed or revoked")
        _ = self.db.account_sessions.update_one(
            {"_id": spec.id},
            {
                "$set": {
                    **self.scope,
                    "account_id": spec.id,
                    "status": "ACTIVE",
                    "profile_id": digest([spec.id, spec.origin, spec.external_user_id]),
                    "verified_at": time.time(),
                    "external_user_id": identity,
                }
            },
            upsert=True,
        )
        self.audit(spec.id, "authorize", "allowed")
        return self.info(spec.id)

    def permission(
        self, account: str, role: Role, operation: Operation, origin: str
    ) -> AccountSpec:
        check_running()
        row = self.record(account)
        spec = AccountSpec.model_validate(row["spec"])
        run = self.db.workflow_runs.find_one(
            {
                "_id": self.ctx.run_id,
                **self.scope,
                "kind": "team",
                "queue_binding": self.ctx.model_dump(mode="json"),
                "policy_hash": self.policy.fingerprint(),
                "decision": {"$nin": ["cancel_requested", "cancelled"]},
            }
        )
        worker = document(run.get("team_roles", {})).get(role) if run else None
        if (
            row["status"] != "ACTIVE"
            or spec.policy_version != self.policy.version
            or origin != spec.origin
            or operation not in spec.grants.get(role, [])
            or not isinstance(worker, str)
            or not Registry(self.db, self.policy, self.ctx.worker_path).eligible(
                worker,
                role,
                TypeAdapter(DataClass).validate_python(
                    document(run.get("team_request", {})).get("data_class", "internal")
                )
                if run
                else "internal",
            )
        ):
            self.audit(account, operation, "denied")
            raise ValueError("Account permission denied")
        return spec

    @contextmanager
    def lease(
        self, account: str, *, recovery: bool = False, seconds: int = 90
    ) -> Generator[Document, None, None]:
        _ = self.record(account)
        if not recovery:
            check_running()
        directory = private_state_dir() / "accounts"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        ident = safe_name(account)
        owner = uuid4().hex
        # All local handlers hold the OS lock across their entire operation. A stale DB
        # deadline alone cannot transfer ownership away from a still-running process.
        with locked(directory / (ident + ".lock"), wait=False):
            rows = self.db.account_leases
            _ = rows.update_one(
                {"_id": ident},
                {"$setOnInsert": {"account_id": ident, "fence": 0}},
                upsert=True,
            )
            previous = rows.find_one({"_id": ident}) or {}
            if "owner" in previous and not recovery:
                raise ValueError("Previous account operation requires reconciliation")
            row = rows.find_one_and_update(
                {"_id": ident, "fence": previous["fence"]},
                {
                    "$inc": {"fence": 1},
                    "$set": {
                        "owner": owner,
                        "pid": os.getpid(),
                        "expires_at": time.time() + seconds,
                    },
                },
                return_document=ReturnDocument.AFTER,
            )
            if row is None:
                raise ValueError("Account lease changed")
            guard: Document = {"_id": ident, "owner": owner, "fence": row["fence"]}
            try:
                yield guard
            finally:
                _ = rows.update_one(
                    guard, {"$unset": {"owner": "", "pid": "", "expires_at": ""}}
                )

    def renew(self, guard: Document) -> None:
        check_running()
        if not self.db.account_leases.update_one(
            {**guard, "expires_at": {"$gt": time.time()}},
            {"$set": {"expires_at": time.time() + 90}},
        ).matched_count:
            raise ValueError("Account lease expired")

    def revoke(self, account: str) -> None:
        with self.lease(account, recovery=True):
            _ = self.db.accounts.update_one(
                {**self.scope, "_id": account}, {"$set": {"status": "REVOKED"}}
            )
            _ = self.db.platform_actions.update_many(
                {
                    **self.scope,
                    "snapshot.account_id": account,
                    "status": {"$in": ["WAITING_APPROVAL", "APPROVED"]},
                },
                {"$set": {"status": "INVALIDATED", "active": False}},
            )
            _ = self.db.account_sessions.update_one(
                {"_id": account}, {"$set": {"status": "REVOKED"}}
            )
            self.audit(account, "revoke", "revoked")


def binding_hash(spec: AccountSpec) -> str:
    return digest(spec.model_dump(mode="json"))
