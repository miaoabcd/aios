"""Supervise human-only website login on the separately configured administrator display."""

import os
import subprocess
import sys
import threading

from core.control import Control
from core.documents import Document
from core.emergency import check_running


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
        # Use controller-selected config and project, never a path or DISPLAY from HTTP.
        if (
            ctl.cfg.principal_id != ctl.actor.principal
            or project not in ctl.cfg.projects
        ):
            raise PermissionError("Configured administrator project required")
        from pathlib import Path

        from core.controller_config import Config

        cfg = Config.model_validate_json(
            Path(os.environ["AIOS_CONTROL_CONFIG"]).read_bytes()
        )
        if cfg.principal_id != ctl.actor.principal:
            raise PermissionError("Configured enrollment identity required")
        by = (ctl.actor.principal, project, account)
        with self.lock:
            if any(p.poll() is None for p in self.pending.values()):
                raise ValueError("Administrator display already in use")
            command = [
                sys.executable,
                "-B",
                "-m",
                "tools.accounts",
                "--config",
                os.environ["AIOS_CONTROL_CONFIG"],
                "--policy",
                os.environ["AIOS_TEAM_POLICY"],
                "--project",
                project,
                "website-login",
                account,
            ]
            self.pending[by] = subprocess.Popen(
                command,
                env={**os.environ, "DISPLAY": display, "XAUTHORITY": authority},
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return {"status": "WAITING_HUMAN_LOGIN", "display": display}

    def finish(self, ctl: Control, project: str, account: str) -> Document:
        ctl.admin()
        key = (ctl.actor.principal, project, account)
        with self.lock:
            proc = self.pending.get(key)
            if proc is None:
                raise ValueError("No login in progress")
            _ = proc.communicate(b"\n", timeout=45)
            del self.pending[key]
            if proc.returncode:
                raise ValueError("Account login not verified")
        return ctl.publishing(project).accounts.info(account)

    def close(self) -> None:
        with self.lock:
            for proc in self.pending.values():
                if proc.poll() is None:
                    proc.terminate()
                _ = proc.communicate(timeout=12)
            self.pending.clear()
