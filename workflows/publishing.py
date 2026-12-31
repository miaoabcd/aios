"""Draft review, single-use publication and evidence-based recovery on standalone MongoDB."""

import base64
import hashlib
import json
import time
from datetime import datetime, timezone

from pydantic import SecretStr, TypeAdapter
from pymongo.errors import DuplicateKeyError

from core.account_oauth import revoke_remote, usable
from core.accounts import Accounts, AccountSpec, binding_hash
from core.approvals import Approval, PublishDraft
from core.credential_vault import CredentialVault
from core.documents import Document, document, string_field
from core.emergency import EmergencyStop, action_window, check_running
from core.platform_handlers import (
    AuthRequired,
    PlatformRefused,
    api_call,
    identity,
    profile_dir,
    send_post,
    site_access,
    upload_media,
)
from core.team_policy import Role, digest, safe_name
from core.vault_keys import VaultKeys, vault_directory


class Publishing:
    def __init__(self, accounts: Accounts):
        self.accounts: Accounts = accounts

    def spec(self, account: str) -> AccountSpec:
        return AccountSpec.model_validate(self.accounts.record(account)["spec"])

    def vault(self, spec: AccountSpec) -> CredentialVault:
        if not spec.credential_ref:
            raise ValueError("No registered credential")
        ctx = self.accounts.ctx
        return CredentialVault(
            self.accounts.db,
            VaultKeys(vault_directory()),
            ctx.principal_id,
            ctx.project_id,
            spec.id,
            spec.credential_ref,
        )

    def _identity(self, spec: AccountSpec, *, login: bool = False) -> tuple[str, str]:
        try:
            observed = (
                site_access(spec, login=login)
                if spec.platform == "generic_website"
                else identity(spec, usable(spec, self.vault(spec)))
            )
            if observed[0] != spec.external_user_id:
                raise AuthRequired("External account identity changed")
            return observed
        except AuthRequired:
            _ = self.accounts.db.accounts.update_one(
                {**self.accounts.scope, "_id": spec.id, "status": {"$ne": "REVOKED"}},
                {"$set": {"status": "WAITING_AUTH"}},
            )
            _ = self.accounts.db.account_sessions.update_one(
                {"_id": spec.id}, {"$set": {"status": "WAITING_AUTH"}}
            )
            self.accounts.audit(spec.id, "identity", "waiting_auth")
            raise

    def authorize(self, account: str, *, login: bool = False) -> Document:
        with self.accounts.lease(account):
            spec = self.spec(account)
            if self.accounts.record(account)["status"] == "REVOKED":
                raise ValueError("Account revoked")
            actual, handle = self._identity(spec, login=login)
            return self.accounts.authorize(spec, actual, handle)

    def read(self, account: str, role: Role) -> Document:
        with self.accounts.lease(account) as lease:
            spec = self.spec(account)
            _ = self.accounts.permission(account, role, "read", spec.origin)
            self.accounts.renew(lease)
            _ = self._identity(spec)
            if spec.platform == "generic_website":
                return {"text": site_access(spec, read=True)[1]}
            if spec.platform == "x":
                return self.accounts.info(account)
            # A generic API adapter exposes only the configured resource's text field.
            return {
                "text": string_field(
                    api_call(
                        spec, usable(spec, self.vault(spec)), "GET", spec.read_path
                    ),
                    "text",
                )[:65536]
            }

    def revoke(self, account: str) -> Document:
        spec = self.spec(account)
        self.accounts.revoke(account)
        if spec.platform == "generic_website":
            (profile_dir(spec) / "session.json").unlink(missing_ok=True)
        elif spec.credential_ref:
            vault = self.vault(spec)
            if self.accounts.db.credentials.find_one(
                {**vault.scope, "status": "ACTIVE"}, {"_id": 1}
            ):
                revoke_remote(spec, vault)
                _ = vault.revoke()
        return self.accounts.info(account)

    def action(self, reference: str) -> Approval:
        return Approval(
            self.accounts.db,
            self.accounts.ctx,
            self.accounts.policy,
            "platform:" + safe_name(reference),
        )

    def draft(self, reference: str, raw: bytes, sources: list[str]) -> Document:
        draft = PublishDraft.model_validate_json(raw)
        spec = self.spec(draft.account_id)
        _ = self.accounts.permission(spec.id, "operator", "draft", spec.origin)
        if (
            not spec.persona
            or spec.external_user_id != draft.external_user_id
            or (spec.persona.cite_sources and not sources)
        ):
            raise ValueError("Draft needs its registered account, persona and sources")
        action = self.action(reference)
        snap = action.snapshot(raw)
        body = {
            "snapshot": snap,
            "sources": sources,
            "persona": spec.persona.model_dump(),
            "spec_hash": binding_hash(spec),
        }
        record: Document = {
            **action.scope,
            **body,
            "draft_hash": digest(body),
            "raw": draft.model_dump(mode="json"),
            "status": "DRAFT",
        }
        try:
            _ = self.accounts.db.content_drafts.insert_one(record)
        except DuplicateKeyError:
            if not self.accounts.db.content_drafts.find_one(
                {**action.scope, "draft_hash": record["draft_hash"]}
            ):
                raise ValueError(
                    "Draft reference already binds another version"
                ) from None
        return self.detail(reference)

    def detail(self, reference: str) -> Document:
        row = self.accounts.db.content_drafts.find_one(
            self.action(reference).scope, {"raw": 0, "binding_hash": 0}
        )
        if row is None:
            raise ValueError("Unknown draft")
        return row

    def review(self, reference: str, expected: str, accept: bool) -> Document:
        check_running()
        action = self.action(reference)
        if not self.accounts.db.content_drafts.update_one(
            {**action.scope, "draft_hash": expected, "status": "DRAFT"},
            {
                "$set": {
                    "status": "REVIEWED" if accept else "CHANGES_REQUIRED",
                    "reviewed_by": self.accounts.ctx.principal_id,
                }
            },
        ).matched_count:
            raise ValueError("Draft review conflict")
        return self.detail(reference)

    def _reviewed(self, reference: str) -> tuple[Approval, AccountSpec, bytes]:
        action = self.action(reference)
        row = self.accounts.db.content_drafts.find_one(
            {**action.scope, "status": "REVIEWED"}
        )
        if not row:
            raise ValueError("Reviewed draft required")
        raw = json.dumps(row["raw"]).encode()
        snapshot = action.snapshot(raw)
        spec = self.spec(string_field(snapshot, "account_id"))
        if snapshot != row["snapshot"] or row["spec_hash"] != binding_hash(spec):
            raise ValueError("Draft, media or policy changed since review")
        _ = self.accounts.permission(spec.id, "operator", "publish", spec.origin)
        return action, spec, raw

    def request(self, reference: str, ttl: int = 900) -> Document:
        action, _, raw = self._reviewed(reference)
        return action.request(raw, ttl)

    def _project(self, action: Approval) -> Document:
        row = action.show()
        if row["status"] == "PUBLISHED":
            receipt: Document = {
                **action.scope,
                "account_id": document(row["snapshot"])["account_id"],
                "external_post_id": row["external_post_id"],
                "action_hash": row["action_hash"],
                "published_at": row["published_at"],
            }
            _ = self.accounts.db.publications.create_index(
                [("account_id", 1), ("external_post_id", 1)], unique=True
            )
            _ = self.accounts.db.publications.update_one(
                action.scope, {"$setOnInsert": receipt}, upsert=True
            )
        return row

    def publish(self, reference: str) -> Document:
        action = self.action(reference)
        if action.show()["status"] == "PUBLISHED":
            return self._project(action)
        action, spec, raw = self._reviewed(reference)
        with self.accounts.lease(spec.id) as lease, action_window():
            if self.accounts.record(spec.id)["status"] != "ACTIVE":
                raise ValueError("Account unavailable")
            _ = self._identity(spec)
            start = datetime.now(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            if (
                not spec.persona
                or self.accounts.db.platform_actions.count_documents(
                    {
                        "snapshot.account_id": spec.id,
                        "consumed_at": {"$gte": start},
                        "status": {"$in": ["EXECUTING", "PUBLISHED", "UNKNOWN"]},
                    }
                )
                >= spec.persona.max_posts_per_day
            ):
                raise ValueError("Daily account publication limit")
            secret: SecretStr = usable(spec, self.vault(spec))
            self.accounts.renew(lease)
            snapshot = document(action.show()["snapshot"])
            media: list[tuple[str, bytes]] = []
            for i, m in enumerate(
                TypeAdapter(list[Document]).validate_python(snapshot["media"])
            ):
                blob = base64.b64decode(
                    string_field(action.attachment(i), "base64"), validate=True
                )
                if (
                    hashlib.sha256(blob).hexdigest() != m["sha256"]
                    or len(blob) != m["size"]
                ):
                    raise ValueError("Frozen attachment failed verification")
                media.append((string_field(m, "path"), blob))
            check_running()
            _ = action.claim(raw)
            try:
                media_ids = upload_media(spec, secret, media)
                if not action.rows.update_one(
                    {**action.scope, "status": "EXECUTING"},
                    {"$set": {"media_ids": media_ids}},
                ).matched_count:
                    raise ValueError("Publication receipt unavailable")
                check_running()
                post = send_post(
                    spec, secret, string_field(snapshot, "text"), media_ids
                )
            except EmergencyStop:
                # No create-post request was sent. Never reuse the consumed grant.
                _ = action.rows.update_one(
                    {**action.scope, "status": "EXECUTING"},
                    {"$set": {"status": "INVALIDATED", "active": False, "closed_by": "emergency-stop"}},
                )
                raise
            except PlatformRefused:
                _ = action.rows.update_one(
                    {**action.scope, "status": "EXECUTING"},
                    {"$set": {"status": "FAILED", "active": False}},
                )
                raise
            except (ValueError, KeyError, TypeError):
                _ = action.rows.update_one(
                    {**action.scope, "status": "EXECUTING"},
                    {"$set": {"status": "UNKNOWN"}},
                )
                raise ValueError(
                    "Publication outcome unknown; reconcile before any new send"
                ) from None
            if not action.rows.update_one(
                {**action.scope, "status": "EXECUTING"},
                {
                    "$set": {
                        "status": "PUBLISHED",
                        "external_post_id": post,
                        "published_at": time.time(),
                    }
                },
            ).matched_count:
                raise ValueError("Missing publication receipt; reconciliation required")
        return self._project(action)

    def reconcile(
        self,
        reference: str,
        post_id: str | None = None,
        *,
        confirmed_absent: bool = False,
    ) -> Document:
        if post_id and confirmed_absent:
            raise ValueError("Choose one reconciliation outcome")
        action = self.action(reference)
        row = action.show()
        spec = self.spec(string_field(document(row["snapshot"]), "account_id"))
        with self.accounts.lease(spec.id, recovery=True):
            _ = action.rows.update_one(
                {**action.scope, "status": "EXECUTING"}, {"$set": {"status": "UNKNOWN"}}
            )
            if post_id:
                observed = document(
                    api_call(
                        spec,
                        usable(spec, self.vault(spec)),
                        "GET",
                        "/2/tweets/"
                        + safe_name(post_id)
                        + "?tweet.fields=author_id,attachments",
                    )["data"]
                )
                action_row = action.rows.find_one(action.scope, {"media_ids": 1}) or {}
                keys = TypeAdapter(list[str]).validate_python(
                    document(observed.get("attachments", {})).get("media_keys", [])
                )
                actual_ids = [key.rsplit("_", 1)[-1] for key in keys]
                if (
                    "media_ids" not in action_row
                    or actual_ids != action_row["media_ids"]
                    or observed.get("id") != post_id
                    or observed.get("author_id") != spec.external_user_id
                    or observed.get("text") != document(row["snapshot"])["text"]
                ):
                    raise ValueError(
                        "Platform evidence differs from approved publication"
                    )
                _ = action.rows.update_one(
                    {**action.scope, "status": "UNKNOWN"},
                    {
                        "$set": {
                            "status": "PUBLISHED",
                            "external_post_id": post_id,
                            "published_at": time.time(),
                            "reconciled_by": self.accounts.ctx.principal_id,
                        }
                    },
                )
            elif confirmed_absent:
                _ = action.rows.update_one(
                    {**action.scope, "status": "UNKNOWN"},
                    {
                        "$set": {
                            "status": "FAILED",
                            "active": False,
                            "reconciled_by": self.accounts.ctx.principal_id,
                        }
                    },
                )
        return self._project(action)
