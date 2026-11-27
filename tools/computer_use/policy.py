"""Administrator-owned desktop grants. Hold the lock until an X action returns."""

import json
import os
import secrets
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel

from core.documents import Document
from core.emergency import check_running, epoch
from core.locks import locked


class Grant(BaseModel):
    mode: str = "idle"
    token: str = ""
    expires: float = 0
    remaining: int = 0
    stop_epoch: int = 0


class Policy:
    def __init__(self, root: Path, display: int):
        if not root.is_absolute() or not 1 <= display <= 999:
            raise ValueError(
                "Expected an absolute state root and a private display number"
            )
        self.display: int = display
        self.directory: Path = root / f"display-{display}"
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.stat()
        if (
            self.directory.resolve() != self.directory
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError(
                "Desktop state must be a private directory owned by the controller"
            )

    def _read(self) -> Grant:
        file = self.directory / "grant.json"
        return (
            Grant.model_validate_json(file.read_bytes()) if file.exists() else Grant()
        )

    def _save(self, state: Grant) -> None:
        temporary = self.directory / "grant.new"
        _ = temporary.write_text(state.model_dump_json())
        _ = temporary.replace(self.directory / "grant.json")

    def record(self, operation: str, outcome: str) -> None:
        event: Document = {
            "time": time.time(),
            "display": self.display,
            "operation": operation,
            "outcome": outcome,
        }
        with (self.directory / "audit.jsonl").open("a") as stream:
            _ = stream.write(json.dumps(event) + "\n")

    def grant(self, seconds: int, actions: int) -> str:
        check_running()
        if not 1 <= seconds <= 86400 or not 1 <= actions <= 100000:
            raise ValueError("Invalid grant duration or action limit")
        with locked(self.directory / "gate"):
            previous = self._read()
            if previous.mode == "human" or (
                previous.mode == "worker" and previous.expires > time.time()
            ):
                raise ValueError("Desktop is already allocated")
            token = secrets.token_hex(24)
            self._save(
                Grant(
                    mode="worker",
                    stop_epoch=epoch(),
                    token=token,
                    expires=time.time() + seconds,
                    remaining=actions,
                )
            )
            self.record("grant", "allowed")
            return token

    def change_mode(self, mode: str, *, end_takeover: bool = False) -> None:
        with locked(self.directory / "gate"):
            if self._read().mode == "human" and not end_takeover:
                raise ValueError("Human controller still owns the desktop")
            self._save(Grant(mode=mode))
            self.record(mode, "allowed")

    def _check(self, token: str) -> Grant:
        check_running()
        state = self._read()
        if (
            state.mode != "worker"
            or state.stop_epoch != epoch()
            or not secrets.compare_digest(token, state.token)
            or state.expires <= time.time()
        ):
            raise ValueError("Desktop grant expired or revoked")
        return state

    @contextmanager
    def connect(self, token: str) -> Generator[None, None, None]:
        with locked(self.directory / "gate"):
            _ = self._check(token)
        # Distinct grants have distinct locks. A revoked client can remain connected.
        with locked(self.directory / ("session-" + token), wait=False):
            yield

    @contextmanager
    def action(self, token: str, name: str) -> Generator[None, None, None]:
        with locked(self.directory / "gate"):
            try:
                state = self._check(token)
                if state.remaining <= 0:
                    raise ValueError("Desktop action budget exhausted")
                state.remaining -= 1
                self._save(state)
                self.record(name, "started")
                yield
            except (ValueError, OSError, RuntimeError):
                self.record(name, "denied_or_failed")
                raise
            self.record(name, "finished")
