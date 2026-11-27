"""Versioned Fernet keys owned by the local controller."""

import os
import secrets
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet


def vault_directory() -> Path:
    return Path.home() / ".config" / "aios" / "vault"


def _filename(version: int) -> str:
    if type(version) is not int or not 1 <= version <= 2**31 - 1:
        raise ValueError("Expected a positive 32-bit key version")
    return f"v{version}.key"


class VaultKeys:
    def __init__(self, root: Path):
        self.root: Path = root

    @contextmanager
    def _directory(self, *, create: bool = False) -> Generator[int, None, None]:
        if not self.root.is_absolute() or self.root.resolve() != self.root:
            raise ValueError(
                "Expected an absolute controller key directory without symlinks"
            )
        if create:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        try:
            st = os.fstat(fd)
            if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
                raise ValueError("The controller must own the 0700 key directory")
            yield fd
        finally:
            os.close(fd)

    def create(self, version: int) -> None:
        name = _filename(version)
        with self._directory(create=True) as directory:
            tmp = ".new-" + secrets.token_hex(16)
            fd = os.open(
                tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory
            )
            try:
                with os.fdopen(fd, "wb") as stream:
                    _ = stream.write(Fernet.generate_key())
                    stream.flush()
                    os.fsync(stream.fileno())
                # Publish only the complete key, including when two terminals initialize it.
                os.link(tmp, name, src_dir_fd=directory, dst_dir_fd=directory)
            finally:
                os.unlink(tmp, dir_fd=directory)
                os.fsync(directory)

    def cipher(self, version: int) -> Fernet:
        name = _filename(version)
        with self._directory() as directory:
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            with os.fdopen(fd, "rb") as stream:
                st = os.fstat(fd)
                if (
                    not stat.S_ISREG(st.st_mode)
                    or st.st_uid != os.getuid()
                    or stat.S_IMODE(st.st_mode) != 0o600
                    or st.st_size != 44
                ):
                    raise ValueError("Invalid controller key file or permissions")
                return Fernet(stream.read(44))
