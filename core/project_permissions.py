"""Project-scoped GUI permissions shared by the controller and tool processes."""

import ipaddress
import os
import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from operator import not_
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, field_validator

from core.emergency import action_window
from core.locks import locked
from core.resources import DesktopApp, private_resource_dir
from core.team_policy import PolicyModel, digest, safe_name

MAX_BROWSER_ORIGINS = 64
LOCAL_SITE = "http://127.0.0.1:8787"


def https_origin(value: str) -> str:
    match = re.fullmatch(r"https://([a-zA-Z0-9.-]{1,253})(?::([0-9]{1,5}))?/?", value)
    if not match:
        raise ValueError("Expected an HTTPS origin without a path or credentials")
    host = match[1].lower()
    port = int(match[2] or "443")
    labels = host.split(".")
    if (
        not 1 <= port <= 65535
        or len(labels) < 2
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in labels
        )
    ):
        raise ValueError("Invalid host or port")
    if labels[-1].isdigit():
        address = ipaddress.IPv4Address(host)
        if not address.is_global or address.is_multicast:
            raise ValueError("Public origins only")
    elif labels[-1] in {"local", "localhost", "internal"}:
        raise ValueError("Public origins only")
    return f"https://{host}" + (f":{port}" if port != 443 else "")


def allows_navigation(url: str, origins: tuple[str, ...]) -> bool:
    if "\\" in url or any(ord(c) < 32 for c in url):
        return False
    try:
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return (https_origin(origin) if parsed.scheme == "https" else origin) in origins
    except ValueError:
        return False


def browser_scope(project: str, resource: str, root: Path) -> str:
    return digest([project, resource, str(root.resolve())])


class BrowserSites(PolicyModel):
    local: bool
    public_web: bool = Field(default=False, exclude_if=not_)
    origins: tuple[Annotated[str, AfterValidator(https_origin)], ...] = Field(
        max_length=MAX_BROWSER_ORIGINS
    )

    @field_validator("origins")
    @classmethod
    def distinct(cls, origins: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(origins))

    @property
    def allowed(self) -> tuple[str, ...]:
        return ((LOCAL_SITE,) if self.local else ()) + self.origins


class Permissions(PolicyModel):
    browsers: dict[str, BrowserSites]
    desktops: dict[str, tuple[DesktopApp, ...]]

    @field_validator("desktops")
    @classmethod
    def ordered(
        cls, desktops: dict[str, tuple[DesktopApp, ...]]
    ) -> dict[str, tuple[DesktopApp, ...]]:
        return {key: tuple(sorted(set(apps))) for key, apps in desktops.items()}


class StoredPermissions(Permissions):
    # A repeated approval cannot restore an origin that an administrator later removed.
    site_grants: dict[str, str] = Field(default_factory=dict)


class PermissionEdit(PolicyModel):
    revision: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    permissions: Permissions


class PermissionView(PermissionEdit):
    local_sites: list[str]


class SiteCapacity(ValueError):
    def __init__(self):
        super().__init__(f"该浏览器已达到 {MAX_BROWSER_ORIGINS} 个来源上限。请管理员移除不再需要的来源，再批准原申请。")


class RevisionChanged(ValueError):
    pass


def _path(root: Path, project: str) -> Path:
    project = safe_name(project)
    directory = private_resource_dir(root, "permissions")
    return directory / (project + ".json")


def _read(path: Path) -> StoredPermissions:
    try:
        return StoredPermissions.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return StoredPermissions(browsers={}, desktops={})


@contextmanager
def session_permissions(
    root: Path, project: str | None
) -> Generator[Permissions, None, None]:
    if project is None:
        yield Permissions(browsers={}, desktops={})
        return
    path = _path(root, project)
    with locked(path.with_suffix(".lock"), shared=True):
        yield _read(path)


def _view(defaults: Permissions, saved: Permissions) -> PermissionView:
    local_sites = sorted(key for key, sites in defaults.browsers.items() if sites.local)
    browsers: dict[str, BrowserSites] = {}
    for key, baseline in defaults.browsers.items():
        sites = saved.browsers.get(key, baseline)
        browsers[key] = BrowserSites(
            local=baseline.local and sites.local, origins=sites.origins, public_web=sites.public_web
        )
    effective = Permissions(
        browsers=browsers,
        desktops={
            k: saved.desktops.get(k, apps) for k, apps in defaults.desktops.items()
        },
    )
    revision = digest([local_sites, effective.model_dump(mode="json")])
    return PermissionView(
        revision=revision, permissions=effective, local_sites=local_sites
    )


def project_permissions(
    root: Path, project: str, defaults: Permissions, edit: PermissionEdit | None
) -> PermissionView:
    if edit is None:
        with session_permissions(root, project) as saved:
            return _view(defaults, saved)
    path = _path(root, project)
    with action_window(), locked(path.with_suffix(".lock"), wait=False):
        saved = _read(path)
        current = _view(defaults, saved)
        if current.revision != edit.revision:
            raise RevisionChanged("Project permissions changed")
        changes = edit.permissions
        if (
            changes.browsers.keys() != defaults.browsers.keys()
            or changes.desktops.keys() != defaults.desktops.keys()
        ):
            raise ValueError("Resource bindings changed")
        if any(
            sites.local and key not in current.local_sites
            for key, sites in changes.browsers.items()
        ):
            raise ValueError("No registered local site")
        if changes != current.permissions:
            _write(
                path,
                StoredPermissions(
                    browsers=changes.browsers,
                    desktops=changes.desktops,
                    site_grants=saved.site_grants,
                ),
            )
        return _view(defaults, changes)


def _write(path: Path, settings: StoredPermissions) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        _ = stream.write(settings.model_dump_json())
        stream.flush()
        os.fsync(stream.fileno())
    _ = temporary.replace(path)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def grant_requested_site(
    root: Path,
    project: str,
    defaults: Permissions,
    key: str,
    origin: str,
    reference: str,
    record_approval: Callable[[], None] | None = None,
) -> bool:
    """Apply a human decision exactly once, preserving concurrent administrator edits."""
    path = _path(root, project)
    with action_window(), locked(path.with_suffix(".lock"), wait=False):
        saved = _read(path)
        sites = _view(defaults, saved).permissions.browsers[key]
        origin = https_origin(origin)
        if reference in saved.site_grants:
            if record_approval is not None:
                raise ValueError("Site request has already been decided")
            return origin in sites.origins
        origins = tuple(dict.fromkeys((*sites.origins, origin)))
        if len(origins) > MAX_BROWSER_ORIGINS:
            raise SiteCapacity()
        change = BrowserSites(local=sites.local, origins=origins, public_web=sites.public_web)
        if record_approval is not None:
            record_approval()
        _write(
            path,
            StoredPermissions(
                browsers={**saved.browsers, key: change},
                desktops=saved.desktops,
                site_grants={**saved.site_grants, reference: origin},
            ),
        )
        return True
