"""Supervise human-only website login on the separately configured administrator display."""

import os
import subprocess
import sys
import tempfile
import threading

from core.control import Control
from core.documents import Document
from core.emergency import check_running, private_state_dir
from tools.accounts import dedicated_display


class WebLogins:
    def __init__(self):
        self.pending: dict[tuple[str, str, str], subprocess.Popen[bytes]] = {}
        self.lock: threading.Lock = threading.Lock()

    def start(self, ctl: Control, project: str, account: str) -> Document:
        ctl.admin()
        check_running()
        display = os.environ.get("AIOS_LOGIN_DISPLAY")
        authority = os.environ.get("AIOS_LOGIN_AUTHORITY")
        if not display or not authority:
            raise ValueError("Configure the dedicated human login display")
        cfg = ctl.config(project)
        dedicated_display(cfg, ctl.db, display)
        by = (ctl.actor.principal, project, account)
        with self.lock:
            if any(p.poll() is None for p in self.pending.values()):
                raise ValueError("Administrator display already in use")
            # Pass the authorized principal and concrete project binding to the child.
            # An anonymous descriptor remains readable after the parent closes its copy.
            with tempfile.TemporaryFile(dir=private_state_dir()) as snapshot:
                _ = snapshot.write(cfg.model_dump_json().encode())
                _ = snapshot.seek(0)
                command = [
                    sys.executable,
                    "-B",
                    "-m",
                    "tools.accounts",
                    "--config",
                    f"/proc/self/fd/{snapshot.fileno()}",
                    "--policy",
                    os.environ["AIOS_TEAM_POLICY"],
                    "--project",
                    project,
                    "website-login",
                    account,
                ]
                self.pending[by] = subprocess.Popen(
                    command,
                    pass_fds=(snapshot.fileno(),),
                    env={**os.environ, "DISPLAY": display, "XAUTHORITY": authority},
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        return {"status": "WAITING_HUMAN_LOGIN", "display": display}

    def finish(self, ctl: Control, project: str, account: str) -> Document:
        ctl.admin()
        service = ctl.publishing(project)
        key = (ctl.actor.principal, project, account)
        with self.lock:
            proc = self.pending.get(key)
            if proc is None:
                raise ValueError("No login in progress")
            _ = proc.communicate(b"\n", timeout=45)
            del self.pending[key]
            if proc.returncode:
                raise ValueError("Account login not verified")
        return service.accounts.info(account)

    def close(self) -> None:
        with self.lock:
            for proc in self.pending.values():
                if proc.poll() is None:
                    proc.terminate()
                _ = proc.communicate(timeout=12)
            self.pending.clear()
