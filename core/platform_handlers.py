"""Fixed account operations on the registered origin. Credentials stay in the controller."""

import base64
import json
import mimetypes
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import BrowserContext, Route, sync_playwright
from pydantic import SecretStr

from core.accounts import AccountSpec
from core.documents import Document, document, load_document, string_field
from core.emergency import check_running, private_state_dir
from core.team_policy import digest, safe_name


class AuthRequired(ValueError):
    """The operator must renew this account's session."""


class PlatformRefused(ValueError):
    """The create-post request was explicitly rejected."""


class PlatformError(ValueError):
    """A redacted platform failure."""


def api_call(
    spec: AccountSpec,
    secret: SecretStr,
    method: str,
    path: str,
    payload: Document | None = None,
) -> Document:
    if method == "POST":
        check_running()
    value = secret.get_secret_value()
    token = (
        string_field(load_document(value), "access_token")
        if value.startswith("{")
        else value
    )
    try:
        with (
            httpx.Client(timeout=12, follow_redirects=False, trust_env=False) as client,
            client.stream(
                method,
                spec.origin + path,
                headers={"Authorization": "Bearer " + token},
                json=payload,
            ) as response,
        ):
            if (
                method == "POST"
                and path == "/2/tweets"
                and response.status_code in (400, 401, 403, 413, 422, 429)
            ):
                raise PlatformRefused("Platform rejected the post")
            if response.status_code in (401, 403):
                raise AuthRequired("Account authorization required")
            if not 200 <= response.status_code < 300:
                raise PlatformError(f"Platform returned HTTP {response.status_code}")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > 1024 * 1024:
                    raise PlatformError("Platform response too large")
            return load_document(bytes(body))
    except httpx.HTTPError:
        raise PlatformError("Platform transport unavailable") from None


def identity(spec: AccountSpec, secret: SecretStr) -> tuple[str, str]:
    data = api_call(
        spec,
        secret,
        "GET",
        "/2/users/me" if spec.platform == "x" else spec.identity_path,
    )
    user = document(data["data"]) if spec.platform == "x" else data
    return safe_name(string_field(user, "id")), string_field(user, "username")


def upload_media(
    spec: AccountSpec, secret: SecretStr, media: list[tuple[str, bytes]]
) -> list[str]:
    if spec.platform != "x":
        raise PlatformError("Account does not support posting")
    ids: list[str] = []
    for name, data in media:
        typ = mimetypes.guess_type(name)[0]
        if typ not in ("image/jpeg", "image/png", "image/webp"):
            raise PlatformError("Unsupported publication image")
        upload = api_call(
            spec,
            secret,
            "POST",
            "/2/media/upload",
            {
                "media": base64.b64encode(data).decode(),
                "media_category": "tweet_image",
                "media_type": typ,
            },
        )
        ids.append(safe_name(string_field(document(upload["data"]), "id")))
    return ids


def send_post(
    spec: AccountSpec, secret: SecretStr, text: str, media_ids: list[str]
) -> str:
    if spec.platform != "x":
        raise PlatformError("Account does not support posting")
    post: Document = {"text": text}
    if media_ids:
        post["media"] = {"media_ids": media_ids}
    result = api_call(spec, secret, "POST", "/2/tweets", post)
    return safe_name(string_field(document(result["data"]), "id"))


def profile_dir(spec: AccountSpec) -> Path:
    return (
        private_state_dir()
        / "profiles"
        / digest([spec.id, spec.origin, spec.external_user_id])
    )


@contextmanager
def website(
    spec: AccountSpec, *, login: bool = False
) -> Generator[BrowserContext, None, None]:
    if spec.platform != "generic_website":
        raise ValueError("Expected a website registration")
    folder = profile_dir(spec)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Use a fresh browser per lease. Persist only the session after identity verification.
    # No browser process ever owns a shared on-disk profile after a controller crash.
    saved = folder / "session.json"
    chrome = os.environ.get("AIOS_CHROMIUM")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=chrome,
            headless=not login,
            args=[
                "--disable-background-networking",
                "--disable-quic",
                "--disable-webrtc",
            ],
        )
        context = browser.new_context(
            storage_state=str(saved) if saved.exists() else None,
            service_workers="block",
            accept_downloads=False,
        )

        def restrict(route: Route) -> None:
            u = urlsplit(route.request.url)
            if f"{u.scheme}://{u.netloc}" == spec.origin and (
                login or route.request.method in ("GET", "HEAD")
            ):
                route.continue_()
            else:
                route.abort()

        _ = context.route("**/*", restrict)
        _ = context.route_web_socket("**/*", lambda ws: ws.close())
        try:
            yield context
        finally:
            context.close()
            browser.close()


def site_access(
    spec: AccountSpec, *, login: bool = False, read: bool = False
) -> tuple[str, str]:
    with website(spec, login=login) as browser:
        page = browser.new_page()
        if login:
            _ = page.goto(spec.origin + spec.login_path)
            _ = input("Complete login in the dedicated browser, then press Enter: ")
        _ = page.goto(spec.origin + spec.identity_path)
        element = page.locator(spec.identity_selector)
        if (
            not element.count()
            or element.get_attribute("data-account-id") != spec.external_user_id
        ):
            raise AuthRequired("Website account requires verified login")
        handle = element.inner_text()[:128]
        if login:
            folder = profile_dir(spec)
            tmp = folder / "session.new"
            tmp.touch(mode=0o600, exist_ok=True)
            _ = tmp.write_text(json.dumps(browser.storage_state()))
            _ = tmp.replace(folder / "session.json")
        if read:
            _ = page.goto(spec.origin + spec.read_path)
            return spec.external_user_id, page.locator(spec.read_selector).inner_text()[
                :65536
            ]
        return spec.external_user_id, handle
