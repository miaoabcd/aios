"""Coordinate direct GUI clients and scheduled jobs on the same controller host."""

import os
import re
import secrets
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Literal

from core.locks import ResourceBusy, locked

DesktopApp = Literal["editor", "writer"]
DEFAULT_DESKTOP_APPS: frozenset[DesktopApp] = frozenset({"editor"})


def default_resource_root() -> Path:
    return Path.home() / ".local/state/multiagents/resources"


def _folder(root: Path, key: str) -> Path:
    if not re.fullmatch(
        r"(desktop:[1-9][0-9]{0,2}|browser:[A-Za-z0-9_-]{1,80})", key
    ):
        raise ValueError("Invalid resource root or identifier")
    return private_resource_dir(root, key)


def private_resource_dir(root: Path, name: str) -> Path:
    if not root.is_absolute() or not re.fullmatch(r"[A-Za-z0-9_:-]+", name):
        raise ValueError("Invalid resource directory")
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    folder = root / name
    folder.mkdir(mode=0o700, exist_ok=True)
    for directory in (root, folder):
        if (
            directory.resolve() != directory
            or directory.stat().st_uid != os.getuid()
            or directory.stat().st_mode & 0o077
        ):
            raise ValueError("Resource directory must be private to the controller")
    return folder


@contextmanager
def reserve_resources(
    root: Path, keys: Sequence[str], run_id: str
) -> Generator[None, None, None]:
    """Publish controller-only grants while the dispatcher owns the allocation."""
    with ExitStack() as stack:
        for key in sorted(set(keys)):
            folder = _folder(root, key)
            _ = stack.enter_context(locked(folder / "allocation.lock", wait=False))
            # A delegated browser can outlive a crashed controller. Wait for it to disconnect.
            with (
                locked(folder / "clients.lock", wait=False),
                locked(folder / "change.lock"),
            ):
                token = secrets.token_hex(32)
                state = folder / "owner"
                _ = state.write_text(token)
                grant = folder / run_id
                _ = grant.write_text(token)
                _ = stack.callback(grant.unlink, missing_ok=True)
                _ = stack.callback(state.unlink, missing_ok=True)
        yield


@contextmanager
def use_resource(
    root: Path, key: str, run_id: str | None
) -> Generator[Callable[[], None], None, None]:
    folder = _folder(root, key)
    with ExitStack() as stack:
        if run_id is None:
            _ = stack.enter_context(
                locked(folder / "allocation.lock", wait=False, shared=True)
            )
            _ = stack.enter_context(
                locked(folder / "clients.lock", wait=False, shared=True)
            )
            yield lambda: None
            return
        if not re.fullmatch(r"local-[a-f0-9]{64}", run_id):
            raise ValueError("Invalid scheduler run ID")
        token = (folder / run_id).read_text()

        def validate() -> None:
            with locked(folder / "change.lock"):
                if not secrets.compare_digest((folder / "owner").read_text(), token):
                    raise ValueError("Scheduled resource grant expired")
                try:
                    with locked(folder / "allocation.lock", wait=False, shared=True):
                        pass
                except ResourceBusy:
                    return
                raise ValueError("Dispatcher no longer owns the resource")

        _ = stack.enter_context(
            locked(folder / "clients.lock", wait=False, shared=True)
        )
        validate()
        yield validate
