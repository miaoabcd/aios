"""Controller-only storage for credentials bound to a principal, project and account."""

import json

from cryptography.fernet import InvalidToken
from pydantic import SecretStr
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.documents import Document, load_document
from core.team_policy import digest, safe_name
from core.vault_keys import VaultKeys


class CredentialVault:
    def __init__(
        self,
        db: Database[Document],
        keys: VaultKeys,
        principal: str,
        project: str,
        account: str,
        reference: str,
    ):
        self.db: Database[Document] = db
        self.keys: VaultKeys = keys
        self.binding: dict[str, str] = {
            "principal_id": safe_name(principal),
            "project_id": safe_name(project),
            "account_id": safe_name(account),
            "credential_ref": safe_name(reference),
        }
        self.scope: Document = {"_id": digest(self.binding), **self.binding}

    def _seal(self, secret: SecretStr, version: int, revision: int) -> bytes:
        value = secret.get_secret_value()
        if not value or len(value.encode()) > 65536:
            raise ValueError("Credential must contain 1 to 65536 UTF-8 bytes")
        raw = json.dumps(
            {
                "binding": self.binding,
                "key_version": version,
                "revision": revision,
                "secret": value,
            },
            ensure_ascii=False,
        ).encode()
        return self.keys.cipher(version).encrypt(raw)

    def _open(self, row: Document) -> SecretStr:
        version, revision, token = (
            row.get("key_version"),
            row.get("revision"),
            row.get("encrypted_payload"),
        )
        if (
            type(version) is not int
            or type(revision) is not int
            or not isinstance(token, bytes)
        ):
            raise ValueError("Invalid credential record")
        cipher = self.keys.cipher(version)
        try:
            body = load_document(cipher.decrypt(token))
        except (InvalidToken, ValueError):
            raise ValueError("Credential authentication failed") from None
        value = body.get("secret")
        if (
            body.get("binding") != self.binding
            or body.get("revision") != revision
            or body.get("key_version") != version
            or not isinstance(value, str)
        ):
            raise ValueError("Credential binding differs from the record")
        return SecretStr(value)

    def _active(self) -> Document:
        row = self.db.credentials.find_one({**self.scope, "status": "ACTIVE"})
        if row is None:
            raise ValueError("Active credential unavailable")
        return row

    def status(self) -> Document:
        row = self.db.credentials.find_one(
            self.scope,
            {
                "_id": 0,
                "credential_ref": 1,
                "account_id": 1,
                "status": 1,
                "revision": 1,
                "key_version": 1,
            },
        )
        if row is None:
            raise ValueError("Credential unavailable")
        return row

    def store(self, secret: SecretStr, version: int) -> Document:
        token = self._seal(secret, version, 1)
        try:
            _ = self.db.credentials.insert_one(
                {
                    **self.scope,
                    "status": "ACTIVE",
                    "key_version": version,
                    "revision": 1,
                    "encrypted_payload": token,
                }
            )
        except DuplicateKeyError:
            raise ValueError("Credential reference already registered") from None
        return self.status()

    def for_handler(self) -> SecretStr:
        """For a trusted handler after its authorization checks. Never a model tool."""
        return self._open(self._active())

    def replace_secret(self, secret: SecretStr, expected: SecretStr) -> None:
        row = self._active()
        if self._open(row) != expected:
            raise ValueError("Credential has changed")
        version, revision = row["key_version"], row["revision"]
        if type(version) is not int or type(revision) is not int:
            raise ValueError("Invalid credential revision")
        new = self._seal(secret, version, revision + 1)
        if not self.db.credentials.update_one(
            {
                **self.scope,
                "status": "ACTIVE",
                "revision": revision,
                "encrypted_payload": row["encrypted_payload"],
            },
            {"$set": {"encrypted_payload": new}, "$inc": {"revision": 1}},
        ).matched_count:
            raise ValueError("Credential changed during replacement")

    def rotate(self, version: int) -> Document:
        row = self._active()
        secret = self._open(row)
        current, revision = row["key_version"], row["revision"]
        if (
            not isinstance(current, int)
            or not isinstance(revision, int)
            or version < current
        ):
            raise ValueError("Cannot downgrade the credential key version")
        if version > current:
            token = self._seal(secret, version, revision + 1)
            # Verify the new ciphertext before replacing the only live copy.
            _ = self._open(
                {
                    "key_version": version,
                    "revision": revision + 1,
                    "encrypted_payload": token,
                }
            )
            result = self.db.credentials.update_one(
                {
                    **self.scope,
                    "status": "ACTIVE",
                    "revision": revision,
                    "encrypted_payload": row["encrypted_payload"],
                },
                {
                    "$set": {"key_version": version, "encrypted_payload": token},
                    "$inc": {"revision": 1},
                },
            )
            if not result.matched_count:
                raise ValueError("Credential changed during rotation; check status")
        return self.status()

    def revoke(self) -> Document:
        _ = self.db.credentials.update_one(
            {**self.scope, "status": "ACTIVE"},
            {
                "$set": {"status": "REVOKED"},
                "$unset": {"encrypted_payload": ""},
                "$inc": {"revision": 1},
                "$currentDate": {"revoked_at": True},
            },
        )
        return self.status()
