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

LOGIN_WAIT_SECONDS = 45


def _end_login(proc: subprocess.Popen[bytes]) -> None:
    if proc.stdin is not None and not proc.stdin.closed:
        proc.stdin.close()  # EOF lets the child release the account lease.
    try:
        _ = proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            _ = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            _ = proc.wait()


class WebLogins:
    def __init__(self):
        self.pending: dict[tuple[str, str, str], subprocess.Popen[bytes]] = {}
        self.verified: dict[tuple[str, str, str], subprocess.Popen[bytes]] = {}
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
            check_running()
            if any(p.poll() is None for p in self.pending.values()):
                raise ValueError("Administrator display already in use")
            if previous := self.pending.pop(by, None):
                _end_login(previous)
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
            _ = self.verified.pop(by, None)
        return {"status": "WAITING_HUMAN_LOGIN", "display": display}

    def finish(self, ctl: Control, project: str, account: str) -> Document:
        ctl.admin()
        service = ctl.publishing(project)
        key = (ctl.actor.principal, project, account)
        with self.lock:
            proc = self.pending.get(key)
            if proc is None:
                if key in self.verified:
                    return service.accounts.info(account)
                raise ValueError("No login in progress")
            if proc.stdin is not None and not proc.stdin.closed:
                try:
                    with proc.stdin as confirmation:
                        _ = confirmation.write(b"\n")
                except BrokenPipeError:
                    pass  # The exit status below reports failure before confirmation.
        try:
            code = proc.wait(timeout=LOGIN_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            return {"status": "VERIFYING_LOGIN"}
        with self.lock:
            if self.pending.get(key) is not proc:
                if not code and self.verified.get(key) is proc:
                    return service.accounts.info(account)
                raise ValueError("Login session ended")
            if code:
                del self.pending[key]
                raise ValueError("Account login not verified")
            info = service.accounts.info(account)
            _ = self.pending.pop(key, None)
            self.verified[key] = proc
            return info

    def revoke(self, ctl: Control, project: str, account: str) -> Document:
        ctl.admin()
        service = ctl.publishing(project)
        key = (ctl.actor.principal, project, account)
        with self.lock:
            _ = self.verified.pop(key, None)
            proc = self.pending.pop(key, None)
            if proc is not None:
                _end_login(proc)
            return service.revoke(account)

    def close(self) -> None:
        with self.lock:
            for proc in self.pending.values():
                _end_login(proc)
            self.pending.clear()
            self.verified.clear()
