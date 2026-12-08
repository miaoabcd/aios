"""File inventories and safe copying shared by backup, staging and activation."""

import hashlib
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path

from core.attachments import file_sha256

ModeObserver = Callable[[str, str], None]


def checked_link(path: Path, target: str, boundary: Path) -> str:
    if Path(target).is_absolute() or not (
        path.parent / target
    ).resolve().is_relative_to(boundary):
        raise ValueError(f"Backup requires a relative link contained in its source: {path}")
    return "link:" + hashlib.sha256(os.fsencode(target)).hexdigest()


def inventory(
    path: Path, name: str, *, destination: Path | None = None, check_only: bool = False,
    on_mode: ModeObserver | None = None,
) -> dict[str, str]:
    """Copy and hash from the same read. Record relative links without following them."""
    result: dict[str, str] = {}
    boundary = path

    def visit(source: Path, key: str, dst: Path | None) -> None:
        mode = source.lstat().st_mode
        if on_mode is not None and (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            on_mode(key, format(stat.S_IMODE(mode), "04o"))
        if stat.S_ISLNK(mode):
            target = os.readlink(source)
            digest = checked_link(source, target, boundary)
            if not check_only:
                result[key] = digest
            if dst is not None:
                dst.symlink_to(target)
        elif stat.S_ISDIR(mode):
            if not check_only:
                result[key] = "directory"
            if dst is not None:
                dst.mkdir(mode=0o700)
            for entry in source.iterdir():
                visit(
                    entry,
                    f"{key}/{entry.name}",
                    dst / entry.name if dst is not None else None,
                )
            if dst is not None:
                shutil.copystat(source, dst)
        elif stat.S_ISREG(mode):
            if check_only:
                return
            if dst is None:
                result[key] = file_sha256(source)
            else:
                sha = hashlib.sha256()
                with source.open("rb") as src, dst.open("xb") as out:
                    for block in iter(lambda: src.read(1024 * 1024), b""):
                        _ = out.write(block)
                        sha.update(block)
                shutil.copystat(source, dst)
                result[key] = sha.hexdigest()
        else:
            raise ValueError(f"Unsupported backup file: {source}")

    visit(path, name, destination)
    return result
