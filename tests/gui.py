"""Shared startup and teardown for the real private desktop acceptance tests."""

import os
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from tools.computer_use.desktop import Desktop
from tools.computer_use.policy import Policy

ADMIN = [sys.executable, "-B", "-m", "tools.computer_use.admin"]


def chrome_executable() -> Path:
    return Path(
        os.environ.get(
            "AIOS_CHROME",
            str(
                Path.home()
                / ".local/share/multiagents/browsers/chromium-1255/chrome-linux64/chrome"
            ),
        )
    )


@contextmanager
def private_desktop(root: Path) -> Generator[Desktop, None, None]:
    display = next(
        n
        for n in range(100, 999)
        if not Path(f"/tmp/.X11-unix/X{n}").exists()
        and not Path(f"/tmp/.X{n}-lock").exists()
    )
    desktop = Desktop(Policy(root, display))
    with ExitStack() as cleanup:
        log = cleanup.enter_context((root / "start.log").open("wb"))
        process = cleanup.enter_context(
            subprocess.Popen(
                [*ADMIN, "start", "--root", str(root), "--display", str(display)],
                stdout=log,
                stderr=log,
            )
        )
        _ = cleanup.callback(process.terminate)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and process.poll() is None:
            try:
                if desktop.command("wmctrl", "-m").startswith(b"Name: Xfwm"):
                    break
            except RuntimeError:
                pass
            time.sleep(0.1)
        else:
            raise RuntimeError((root / "start.log").read_text()[-2000:])
        yield desktop
