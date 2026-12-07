"""Project-scoped GUI permissions shared by the controller and tool processes."""

import ipaddress
import os
import re
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, field_validator

from core.emergency import action_window
from core.locks import locked
from core.resources import DesktopApp, private_resource_dir
from core.team_policy import PolicyModel, digest, safe_name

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
    except ValueError:
        return False
    authority = parsed.netloc.lower()
    if parsed.scheme == "https":
        authority = authority.removesuffix(":443")
    return f"{parsed.scheme}://{authority}" in origins


class BrowserSites(PolicyModel):
    local: bool
    origins: tuple[Annotated[str, AfterValidator(https_origin)], ...] = Field(
        max_length=64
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


class PermissionEdit(PolicyModel):
    revision: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    permissions: Permissions


class PermissionView(PermissionEdit):
    local_sites: list[str]


class RevisionChanged(ValueError):
    pass


def _path(root: Path, project: str) -> Path:
    project = safe_name(project)
    directory = private_resource_dir(root, "permissions")
    return directory / (project + ".json")


def _read(path: Path) -> Permissions:
    try:
        return Permissions.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return Permissions(browsers={}, desktops={})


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
            local=baseline.local and sites.local, origins=sites.origins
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
        current = _view(defaults, _read(path))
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
            temporary = path.with_suffix(".tmp")
            with temporary.open("w") as stream:
                _ = stream.write(changes.model_dump_json())
                stream.flush()
                os.fsync(stream.fileno())
            _ = temporary.replace(path)
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return _view(defaults, changes)
