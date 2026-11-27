"""Identify failures of controller-side verifiers without intercepting worker execution."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from core.cancellation import TaskCancelled


class RecoveryError(RuntimeError):
    """The controller lacks sufficient evidence to continue this execution."""


class VerifierError(RuntimeError):
    def __init__(self, directory: Path) -> None:
        super().__init__("Verifier could not complete")
        self.directory: Path = directory


@contextmanager
def running_verifier(directory: Path) -> Generator[None, None, None]:
    try:
        yield
    except (RecoveryError, TaskCancelled):
        raise
    except Exception as exc:
        raise VerifierError(directory) from exc
