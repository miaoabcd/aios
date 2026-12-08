"""Read controller-bound artifacts by their project-relative names."""

import hashlib
import os
import stat
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO


@contextmanager
def open_attachment(
    root: Path, reference: str, *, single_link: bool = False
) -> Generator[BinaryIO, None, None]:
    path = Path(reference)
    if (
        path.is_absolute()
        or path == Path()
        or ".." in path.parts
        or str(path) != reference
    ):
        raise ValueError("Expected a project-relative attachment path")
    # Open each component relative to its pinned parent, even if a worker renames it.
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent = os.open(root, directory)
        _ = stack.callback(os.close, parent)
        for part in path.parts[:-1]:
            parent = os.open(part, directory, dir_fd=parent)
            _ = stack.callback(os.close, parent)
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent
        )
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (single_link and info.st_nlink != 1):
                raise ValueError("Expected a regular attachment file")
            yield stream


def attachment_bytes(root: Path, reference: str, limit: int) -> bytes:
    with open_attachment(root, reference) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Attachments exceed the size limit")
    return data


def stream_sha256(stream: BinaryIO) -> str:
    checksum = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        checksum.update(block)
    return checksum.hexdigest()


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return stream_sha256(stream)
