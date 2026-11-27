"""Local process ownership for controller-managed files on a single host."""

import fcntl
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


class ResourceBusy(ValueError):
    """A different controller or live client holds this resource."""


@contextmanager
def locked(
    path: Path, *, wait: bool = True, shared: bool = False
) -> Generator[None, None, None]:
    with path.open("a+b") as stream:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(stream, mode | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise ResourceBusy("Resource is already in use") from None
        yield
