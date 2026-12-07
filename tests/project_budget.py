"""Project accounting on standalone MongoDB and an actual kernel-bounded project volume."""

import errno
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from core.documents import load_document, string_field
from core.project_budget import (
    ProjectBudget,
    ProjectLimitReached,
    ProjectLimits,
    disk_usage,
)
from tests.mongo_recovery import DB, AuthenticatedMongoTestCase, client


def exercise_volume(root: Path) -> None:
    capacity = 1024 * 1024
    _ = subprocess.run(
        ["mount", "-t", "tmpfs", "-o", f"size={capacity}", "tmpfs", str(root)],
        check=True,
    )
    workspace = root / "work"
    workspace.mkdir()
    paths = (workspace, root / "artifacts")
    config = load_document(sys.stdin.buffer.read())
    with client(
        string_field(config, "uri"),
        username="controller",
        password=string_field(config, "password"),
        authSource=DB,
    ) as mongo:
        budget = ProjectBudget(mongo[DB], "mounted", *paths)
        _ = budget.configure(ProjectLimits(disk_bytes=capacity))
        other = ProjectBudget(mongo[DB], "second", *paths)
        try:
            _ = other.configure(ProjectLimits(disk_bytes=capacity))
        except ValueError as exc:
            assert "already owns" in str(exc)
        else:
            raise AssertionError("two projects claimed the same bounded volume")
        budget.reserve("before-write")
        assert disk_usage(root, paths, capacity)["capacity_bytes"] == capacity
        try:
            _ = (workspace / "oversize").write_bytes(bytes(capacity + 1))
        except OSError as exc:
            assert exc.errno == errno.ENOSPC
        else:
            raise AssertionError("kernel allowed a write above capacity")
        assert disk_usage(root, paths, capacity)["available_bytes"] == 0
        try:
            budget.reserve("after-write")
        except ProjectLimitReached as exc:
            assert exc.resource == "disk_bytes"
        else:
            raise AssertionError("admission allowed work on a full volume")
        (workspace / "oversize").unlink()
        budget.reserve("after-write")
        assert budget.status()["events"] == 2
        assert disk_usage(root, paths, capacity)["available_bytes"] == capacity
        _ = subprocess.run(
            ["mount", "-t", "tmpfs", "tmpfs", str(workspace)], check=True
        )
        try:
            _ = disk_usage(root, paths, capacity)
        except ProjectLimitReached as exc:
            assert exc.resource == "disk_bytes"
        else:
            raise AssertionError("nested mount escaped accounting")


class ProjectBudgetTests(AuthenticatedMongoTestCase):
    def test_concurrent_limits_replay_and_utc_rollover(self):
        budget = ProjectBudget(self.db, "p", self.root, self.root)
        _ = budget.configure(ProjectLimits(daily_calls=3, daily_events=4))

        def attempt(i: int) -> bool:
            try:
                budget.reserve(str(i), call=True)
                return True
            except ProjectLimitReached as exc:
                self.assertEqual(exc.resource, "daily_calls")
                return False

        def same_event(_: int) -> None:
            budget.reserve("event")

        with patch("core.project_budget.utc_day", return_value="2026-12-01"):
            with ThreadPoolExecutor(max_workers=8) as pool:
                self.assertEqual(sum(pool.map(attempt, range(20))), 3)
                _ = list(pool.map(same_event, range(8)))
            self.assertEqual(budget.status()["events"], 4)
            with self.assertRaisesRegex(ProjectLimitReached, "daily_events"):
                budget.reserve("extra")
            same = ProjectBudget(self.db, "p", self.root, self.root)
            self.assertEqual(same.status()["calls"], 3)
            different = ProjectBudget(self.db, "p", self.root / "other", self.root)
            _ = different.configure(ProjectLimits(daily_calls=1))
            different.reserve("separate", call=True)
            self.assertEqual(different.status()["calls"], 1)
        with patch("core.project_budget.utc_day", return_value="2026-12-02"):
            budget.reserve("event")
            self.assertEqual(budget.status()["events"], 0)
            budget.reserve("extra", call=True)
            self.assertEqual(budget.status()["calls"], 1)

    def test_kernel_capacity_and_invalid_host_volume(self):
        budget = ProjectBudget(self.db, "p", self.root, self.root)
        with self.assertRaisesRegex(ProjectLimitReached, "disk_bytes"):
            _ = budget.configure(ProjectLimits(disk_bytes=1024 * 1024))
        self.assertFalse(budget.status()["configured"])
        volume = self.root / "volume"
        volume.mkdir()
        _ = subprocess.run(
            [
                "unshare",
                "--user",
                "--map-root-user",
                "--mount",
                "--propagation",
                "private",
                sys.executable,
                "-B",
                "-m",
                "tests.project_budget",
                str(volume),
            ],
            input=json.dumps({"uri": self.uri, "password": self.password}).encode(),
            check=True,
            timeout=20,
        )
        self.assertFalse(os.path.ismount(volume))


if __name__ == "__main__":
    exercise_volume(Path(sys.argv[1]))
