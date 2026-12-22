"""Independent copies of the verified Drive payload, never inputs to a later worker."""

import hashlib
import os
import stat
import subprocess
from contextlib import ExitStack, suppress
from datetime import date
from pathlib import Path
from uuid import uuid4

from core.attachments import stream_sha256
from core.documents import Document, string_field
from workflows.deliverables import valid_name


def _matches(directory: int, name: str, sha: str) -> bool | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as existing:
        info = os.fstat(existing.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Unexpected workspace entry")
        return stream_sha256(existing) == sha


def save_copy(workspace: Path, delivery: Document, name: str, path: Path, sha: str, *, rejected: bool = False) -> str:
    """Never overwrite a local edit or follow a link into another project."""
    parts = ["交付"]
    if "delivery_parent" in delivery:
        parts.append(valid_name(string_field(delivery, "delivery_parent")))
    if "day" in delivery:
        parts.append(date.fromisoformat(string_field(delivery, "day")).isoformat())
    if "delivery_subfolder" in delivery:
        parts.append(valid_name(string_field(delivery, "delivery_subfolder")))
    elif delivery.get("separate_longform_folder") and "day" in delivery:
        parts.append("长文")
    if rejected:
        parts.append("退稿")
    name = valid_name(name)
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    if workspace.resolve(strict=True) != workspace or not (workspace / ".git").is_dir() or (workspace / ".git").is_symlink():
        raise ValueError("Expected the configured project worktree")
    with ExitStack() as stack:
        folder = os.open(workspace, flags)
        _ = stack.callback(os.close, folder)
        for part in parts:
            with suppress(FileExistsError):
                os.mkdir(part, mode=0o700, dir_fd=folder)
            folder = os.open(part, flags, dir_fd=folder)
            _ = stack.callback(os.close, folder)
        match = _matches(folder, name, sha)
        if match is False:
            suffix = Path(name).suffix
            stem = name.removesuffix(suffix).encode()[:180].decode(errors="ignore")
            name = valid_name(f"{stem}-{sha[:12]}{suffix}")
            match = _matches(folder, name, sha)
            if match is False:
                raise ValueError("Conflicting local edits")
        dest = str(Path(*parts, name))
        _ = subprocess.run(
            ["/usr/bin/git", "-c", "core.fsmonitor=false", "check-ignore", "-q", "--", dest],
            cwd=workspace, env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"},
            capture_output=True, timeout=5, check=True,
        )
        if match:
            return dest
        temp = ".delivery-" + uuid4().hex
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
        try:
            checksum = hashlib.sha256()
            with os.fdopen(fd, "wb") as output, path.open("rb") as source:
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    checksum.update(block)
                    _ = output.write(block)
                output.flush()
                os.fsync(fd)
            if checksum.hexdigest() != sha:
                raise ValueError("Source changed during workspace copy")
            os.link(temp, name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
        finally:
            os.unlink(temp, dir_fd=folder)
        return dest
