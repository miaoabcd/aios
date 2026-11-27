"""Carry a controller-owned cancellation check through one synchronous execution."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar


class TaskCancelled(Exception):
    """The controller has durably accepted a stop for this run."""


cancellation_check = ContextVar[Callable[[], None] | None]("cancellation_check", default=None)


@contextmanager
def monitor_cancellation(check: Callable[[], None]) -> Generator[None, None, None]:
    token = cancellation_check.set(check)
    try:
        check()
        yield
        check()
    finally:
        cancellation_check.reset(token)
