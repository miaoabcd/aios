"""Local failure receipts survive database outages and Telegram service restarts."""

import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from core.emergency import private_state_dir


@contextmanager
def backup_attempt(phase: Literal["preflight", "snapshot"]) -> Generator[None, None, None]:
    complete = False
    try:
        yield
        complete = True
    finally:
        # A notification failure must not hide the cause of the original backup failure.
        with suppress(OSError, ValueError):
            root = private_state_dir()
            flag = root / "backup-preflight.failed"
            if complete:
                if phase == "preflight":
                    flag.unlink(missing_ok=True)
            elif phase == "snapshot" or not flag.exists():
                (root / f"backup-{phase}-{time.time_ns()}.pending").touch(mode=0o600, exist_ok=False)
                if phase == "preflight":
                    flag.touch(mode=0o600)


def pending_alerts() -> Iterator[tuple[Path, str]]:
    for phase, label, unit in (("preflight", "备份预检", "health"), ("snapshot", "自动备份", "backup")):
        for path in private_state_dir().glob(f"backup-{phase}-*.pending"):
            stamp = path.stem.split("-")[-1]
            if not (len(stamp) == 19 and stamp.isascii() and stamp.isdecimal()):
                continue
            when = datetime.fromtimestamp(int(stamp) / 1e9, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            yield path, (f"AIOS {label}失败 · {when}\n"
                         + "请核对最近成功的快照，并在服务器查看日志。\n"
                         + f"journalctl --user -u aios-{unit}.service -n 50")
