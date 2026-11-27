"""A per-test temporary workspace, allocated when a test first uses it."""

import tempfile
import unittest
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

__all__ = ["WorkspaceTest", "override"]

if TYPE_CHECKING:
    from typing_extensions import override
else:
    # The standalone pipeline tests also run on Python 3.10 without third-party packages.
    _T = TypeVar("_T")

    def override(method: _T) -> _T:
        return method


class WorkspaceTest(unittest.TestCase):
    @cached_property
    def root(self) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(delattr, self, "root")
        return Path(directory.name)

    @property
    def bin_dir(self) -> Path:
        return self.root / "bin"
