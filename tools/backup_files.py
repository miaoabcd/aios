"""File inventories and safe copying shared by backup, staging and activation."""

import hashlib
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path

from core.attachments import file_sha256
from core.documents import is_string_list, load_document, string_field

ModeObserver = Callable[[str, str], None]
NO_EXCLUSIONS: frozenset[str] = frozenset()


def backup_plan(path: Path) -> tuple[dict[str, Path], frozenset[str]]:
    """Only the deployment operator can name rebuildable project directories."""
    entries = load_document(path.read_bytes())
    omitted = entries.pop("exclude_directories", [])
    if not is_string_list(omitted):
        raise ValueError("Expected a list of exact directory names")
    for key in omitted:
        parts = key.split("/")
        if (len(parts) < 4 or parts[0] != "agentWorks" or parts[2] not in {"settings", "browsers", "workspace"}
                or any(p in {"", ".", "..", ".git", "交付"} for p in parts)
                or any(c in key for c in "*?[]\\") or not key.isprintable()):
            raise ValueError(f"Invalid backup directory exclusion: {key!r}")
    return {k: Path(string_field(entries, k)) for k in entries}, frozenset(omitted)


def checked_link(path: Path, target: str, boundary: Path, omitted: set[Path]) -> str:
    link = path.parent / target
    if Path(target).is_absolute() or not (resolved := link.resolve()).is_relative_to(boundary):
        raise ValueError(f"Backup requires a relative link contained in its source: {path}")
    if omitted and any(p.is_relative_to(d) for p in (Path(os.path.normpath(link)), resolved) for d in omitted):
        raise ValueError(f"Retained link points into an excluded directory: {path}")
    return "link:" + hashlib.sha256(os.fsencode(target)).hexdigest()


def inventory(
    path: Path, name: str, *, destination: Path | None = None, check_only: bool = False,
    on_mode: ModeObserver | None = None,
    exclude: frozenset[str] = NO_EXCLUSIONS, skipped: set[str] | None = None,
    interpreters: dict[str, str] | None = None,
) -> dict[str, str]:
    """Copy and hash from the same read. Record relative links without following them."""
    result: dict[str, str] = {}
    boundary = path
    omitted = {path / k.removeprefix(name + "/") for k in exclude if k.startswith(name + "/")}

    links = {path / k.removeprefix(name + "/"): target for k, target in (interpreters or {}).items()
             if k.startswith(name + "/")}
    omitted.update(links)

    def visit(source: Path, key: str, dst: Path | None) -> None:
        mode = source.lstat().st_mode
        if source in links:
            if not stat.S_ISLNK(mode) or os.readlink(source) != links[source]:
                raise ValueError(f"Environment interpreter changed during backup: {source}")
            return
        if source in omitted:
            if not stat.S_ISDIR(mode):
                raise ValueError(f"Excluded path must be a real directory: {source}")
            if skipped is not None:
                skipped.add(key)
            return
        if on_mode is not None and (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            on_mode(key, format(stat.S_IMODE(mode), "04o"))
        if stat.S_ISLNK(mode):
            target = os.readlink(source)
            digest = checked_link(source, target, boundary, omitted)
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
