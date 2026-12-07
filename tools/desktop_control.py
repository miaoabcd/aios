"""Supervise only the loopback viewer children launched by this controller."""

import os
import signal
import socket
import subprocess
import sys
import threading
import time

from core.control import Control
from core.controller_config import BrowserBinding, DesktopBinding
from core.documents import Document
from core.emergency import check_running
from tools.computer_use.desktop import Desktop
from tools.computer_use.policy import Policy


def binding(ctl: Control, project: str, key: str) -> tuple[DesktopBinding, Policy]:
    ctl.human()
    item = ctl.config(project).project_tools.get(project, {}).get(key)
    if not isinstance(item, DesktopBinding) or not key.startswith("desktop:"):
        raise PermissionError("Desktop unavailable")
    return item, Policy(item.root, int(key[8:]))


def screenshot(ctl: Control, project: str, key: str) -> bytes:
    item, policy = binding(ctl, project, key)
    try:
        token = item.grant_file.read_text().strip()
    except FileNotFoundError:
        raise ValueError("Desktop screenshot requires an active grant") from None
    with policy.action(token, "screenshot"):
        result = Desktop(policy).perform("screenshot", {})
    if not isinstance(result, bytes):
        raise TypeError("Desktop returned no image")
    return result


class Viewers:
    def __init__(self):
        self.children: dict[tuple[str, str, str], subprocess.Popen[bytes]] = {}
        self.mutex: threading.Lock = threading.Lock()

    def take(self, ctl: Control, project: str, key: str) -> Document:
        check_running()
        item, policy = binding(ctl, project, key)
        if item.viewer_password_file is None:
            raise ValueError("Desktop has no configured viewer password file")
        target = (ctl.actor.principal, project, key)
        port = item.web_port or 6080 + policy.display
        with self.mutex:
            proc = self.children.get(target)
            if not proc or proc.poll() is not None:
                cmd = [
                    sys.executable,
                    "-B",
                    "-m",
                    "tools.computer_use.admin",
                    "takeover",
                    "--root",
                    str(item.root),
                    "--display",
                    str(policy.display),
                    "--password-file",
                    str(item.viewer_password_file),
                    "--web-port",
                    str(port),
                    "--rfb-port",
                    str(item.rfb_port or 5900 + policy.display),
                ]
                cfg = ctl.config(project)
                browsers = {
                    name: b
                    for name, b in cfg.project_tools[project].items()
                    if name.startswith("browser:") and isinstance(b, BrowserBinding)
                }
                default = "browser:" + project
                if default in browsers or len(browsers) == 1:
                    name = default if default in browsers else next(iter(browsers))
                    browser = browsers[name].model_copy(
                        update={
                            "display": policy.display,
                            "authority": policy.directory / "Xauthority",
                            "persistent": False,
                        }
                    )
                    cmd += [
                        "--browser-args",
                        *browser.args(name.removeprefix("browser:")),
                        "--permission-project",
                        cfg.permission_project(project),
                        "--resource-root",
                        str(cfg.resource_root),
                    ]
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env={
                        k: os.environ[k]
                        for k in (
                            "HOME",
                            "PATH",
                            "LANG",
                            "AIOS_STATE_DIR",
                            "AIOS_BROWSER_PATH",
                        )
                        if k in os.environ
                    },
                )
                self.children[target] = proc
                try:
                    deadline = time.monotonic() + 8
                    while proc.poll() is None and time.monotonic() < deadline:
                        try:
                            with socket.create_connection(
                                ("127.0.0.1", port), timeout=0.15
                            ):
                                break
                        except OSError:
                            time.sleep(0.1)
                    else:
                        raise ValueError("Viewer failed to start")
                except BaseException:
                    self._stop(proc)
                    raise
        return {
            "viewer": f"http://127.0.0.1:{port}/vnc.html?autoconnect=1",
            "mode": "human",
        }

    @staticmethod
    def _stop(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            _ = proc.wait(timeout=12)

    def release(self, ctl: Control, project: str, key: str) -> Document:
        _ = binding(ctl, project, key)
        with self.mutex:
            proc = self.children.pop((ctl.actor.principal, project, key), None)
            if proc:
                self._stop(proc)
        return {"released": True}

    def close(self) -> None:
        with self.mutex:
            for proc in self.children.values():
                self._stop(proc)
            self.children.clear()
