"""Read-only disk inventory. This command never reads file contents or removes files."""

import argparse
import json
import os
import stat
from pathlib import Path


def inventory(project: Path) -> dict[str, dict[str, int]]:
    root = project.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Expected a project directory")
    result: dict[str, dict[str, int]] = {}
    for name, base in (
        ("deliveries", root / "workspace" / "交付"),
        ("evidence", root / "artifacts"),
        ("releases", root / "settings"),
    ):
        result[name] = totals = {"files": 0, "bytes": 0}
        if base.resolve() != base:
            continue
        for folder, dirs, files in os.walk(base, followlinks=False):
            if name == "releases" and Path(folder) == base:
                dirs[:] = [
                    d
                    for d in dirs
                    if d.startswith(("studio-previous-", "replies-previous-"))
                ]
                continue
            dirs[:] = [
                d
                for d in dirs
                if d
                not in {
                    "home",
                    "secrets",
                    "browser_profiles",
                    "profile",
                    "settings",
                    ".git",
                    ".project-skills",
                }
            ]
            for filename in files:
                try:
                    info = (Path(folder) / filename).lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    totals["files"] += 1
                    totals["bytes"] += info.st_size
    return result


class Options(argparse.Namespace):
    project: Path = Path()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("project", type=Path)
    args = parser.parse_args(namespace=Options())
    print(json.dumps(inventory(args.project)))


if __name__ == "__main__":
    main()
