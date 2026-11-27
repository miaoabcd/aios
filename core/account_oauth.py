"""X public-client authorization code + PKCE. All token traffic stays on the registered API origin."""

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import urlencode

import httpx
from pydantic import SecretStr

from core.accounts import Accounts, AccountSpec
from core.credential_vault import CredentialVault
from core.documents import Document, load_document, string_field
from core.platform_handlers import AuthRequired, identity
from core.vault_keys import VaultKeys, vault_directory


def _form(spec: AccountSpec, path: str, fields: dict[str, str]) -> Document:
    try:
        with httpx.Client(timeout=12, follow_redirects=False, trust_env=False) as http:
            response = http.post(spec.origin + path, data=fields)
            if response.status_code not in (200, 204):
                raise AuthRequired("OAuth authorization required")
            return load_document(response.content) if response.content else {}
    except httpx.HTTPError:
        raise AuthRequired("OAuth service unavailable") from None


def _token(spec: AccountSpec, fields: dict[str, str]) -> SecretStr:
    reply = _form(
        spec, "/2/oauth2/token", {**fields, "client_id": spec.oauth_client_id or ""}
    )
    token = string_field(reply, "access_token")
    if not token or str(reply.get("token_type", "")).lower() != "bearer":
        raise AuthRequired("OAuth response missing a bearer token")
    ttl = reply.get("expires_in")
    if type(ttl) is not int or ttl <= 0:
        raise AuthRequired("OAuth response missing a lifetime")
    return SecretStr(
        json.dumps(
            {
                "access_token": token,
                "refresh_token": reply.get("refresh_token"),
                "expires_at": time.time() + ttl,
            }
        )
    )


def _verifier(accounts: Accounts, spec: AccountSpec, ref: str) -> CredentialVault:
    return CredentialVault(
        accounts.db,
        VaultKeys(vault_directory()),
        accounts.ctx.principal_id,
        accounts.ctx.project_id,
        spec.id,
        "pkce-" + ref,
    )


def begin(accounts: Accounts, spec: AccountSpec) -> Document:
    if not spec.oauth_client_id or not spec.redirect_uri:
        raise ValueError("No OAuth application registered")
    if accounts.record(spec.id)["status"] == "REVOKED":
        raise ValueError("Account revoked")
    state = secrets.token_urlsafe(32)
    ref = hashlib.sha256(state.encode()).hexdigest()
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    _ = _verifier(accounts, spec, ref).store(SecretStr(verifier), spec.key_version)
    _ = accounts.db.oauth_requests.insert_one(
        {
            "_id": ref,
            **accounts.scope,
            "account": spec.id,
            "expires_at": time.time() + 600,
            "status": "WAITING",
            "origin": spec.origin,
        }
    )
    base = (
        "https://x.com/i/oauth2/authorize"
        if spec.origin == "https://api.x.com"
        else spec.origin + "/i/oauth2/authorize"
    )
    scope = "tweet.read users.read offline.access"
    if any("publish" in ops for ops in spec.grants.values()):
        scope += " tweet.write media.write"
    return {
        "authorization_url": base
        + "?"
        + urlencode(
            {
                "client_id": spec.oauth_client_id,
                "redirect_uri": spec.redirect_uri,
                "response_type": "code",
                "scope": scope,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
    }


def finish(
    accounts: Accounts, spec: AccountSpec, state: str, code: str, vault: CredentialVault
) -> Document:
    ref = hashlib.sha256(state.encode()).hexdigest()
    with accounts.lease(spec.id):
        if not accounts.db.oauth_requests.find_one_and_update(
            {
                "_id": ref,
                **accounts.scope,
                "account": spec.id,
                "origin": spec.origin,
                "status": "WAITING",
                "expires_at": {"$gt": time.time()},
            },
            {"$set": {"status": "CONSUMED"}},
        ):
            raise ValueError("Authorization state invalid or expired")
        temporary = _verifier(accounts, spec, ref)
        try:
            fresh = _token(
                spec,
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": spec.redirect_uri or "",
                    "code_verifier": temporary.for_handler().get_secret_value(),
                },
            )
            actual, handle = identity(spec, fresh)
            if (
                actual != spec.external_user_id
                or accounts.record(spec.id)["status"] == "REVOKED"
            ):
                raise ValueError("External identity mismatch or account revoked")
            if accounts.db.credentials.find_one(vault.scope, {"_id": 1}):
                vault.replace_secret(fresh, vault.for_handler())
            else:
                _ = vault.store(fresh, spec.key_version)
            return accounts.authorize(spec, actual, handle)
        finally:
            _ = temporary.revoke()


def usable(spec: AccountSpec, vault: CredentialVault) -> SecretStr:
    current = vault.for_handler()
    if not spec.oauth_client_id:
        return current
    payload = load_document(current.get_secret_value())
    if float(str(payload["expires_at"])) > time.time() + 30:
        return current
    refresh = payload.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise AuthRequired("OAuth authorization expired")
    fresh = _token(spec, {"grant_type": "refresh_token", "refresh_token": refresh})
    renewed = load_document(fresh.get_secret_value())
    if not renewed.get("refresh_token"):
        renewed["refresh_token"] = refresh
        fresh = SecretStr(json.dumps(renewed))
    vault.replace_secret(fresh, current)
    return fresh


def revoke_remote(spec: AccountSpec, vault: CredentialVault) -> None:
    if spec.oauth_client_id:
        data = load_document(vault.for_handler().get_secret_value())
        for key in ("refresh_token", "access_token"):
            token = data.get(key)
            if isinstance(token, str) and token:
                _ = _form(
                    spec,
                    "/2/oauth2/revoke",
                    {
                        "client_id": spec.oauth_client_id,
                        "token": token,
                        "token_type_hint": key,
                    },
                )
