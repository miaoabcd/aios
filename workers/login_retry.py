"""Retry only an explicit, pre-work rejection by a trusted subscription CLI."""

import asyncio
import os
import platform
import re
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from core.cancellation import cancellation_check
from core.documents import is_document, load_document
from core.emergency import private_state_dir
from core.locks import ResourceBusy, locked
from core.native_login import WorkerLoginRequired, login_path, private_login


@dataclass(frozen=True)
class SharedLogin:
    engine: str
    executable: Path
    login: Path
    audits: tuple[Path, ...]


active_login = ContextVar[SharedLogin | None]("worker_login", default=None)


def generation(path: Path) -> tuple[int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_mtime_ns


def expired(engine: str, stdout: Path) -> bool:
    # Never treat a tool response, task text, arbitrary stderr or an HTTP 401 alone as a trigger.
    if stdout.stat().st_size > 65536:
        return False
    try:
        if engine == "claude":
            record = load_document(stdout.read_bytes())
            if (record.get("type") != "result" or record.get("is_error") is not True
                    or record.get("api_error_status") != 401 or record.get("num_turns") != 1):
                return False
            message = record.get("result")
        else:
            events = [load_document(line) for line in stdout.read_bytes().splitlines() if line.strip()]
            if not events or any(event.get("type") not in ("thread.started", "turn.started", "error", "turn.failed")
                                 for event in events):
                return False
            event = events[-1]
            error = event.get("error") if event.get("type") == "turn.failed" else event
            if event.get("type") not in ("error", "turn.failed") or not is_document(error):
                return False
            message = error.get("message")
    except (ValueError, RecursionError):
        return False
    if not isinstance(message, str) or re.search(r"\bmcp\b|\b403\b|\b429\b", message, re.IGNORECASE):
        return False
    return bool(re.search(r"\b(?:token[_ -]expired|expired (?:access )?token|(?:access |oauth )?token (?:has |is )?expired)\b",
                          message, re.IGNORECASE))


def codex_binary(executable: Path) -> Path:
    # The npm launcher depends on Node. Use its bundled CLI inside the isolated account RPC.
    with executable.open("rb") as stream:
        header = stream.readline(160)
    if not (header.startswith(b"#!") and b"node" in header):
        return executable
    arch = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine())
    root = executable.parent.parent
    vendor = root / "node_modules" / "@openai" / f"codex-linux-{arch}" / "vendor"
    for base in (vendor, root / "vendor"):
        for relative in ("bin/codex", "codex/codex"):
            candidate = base / (platform.machine() + "-unknown-linux-musl") / relative
            if candidate.is_file():
                return candidate
    raise ValueError("Missing native Codex CLI")


async def renew(client: SharedLogin, model: str | None) -> None:
    if client.engine == "codex":
        from core.codex_master import renew_account

        await renew_account(codex_binary(client.executable))
        return
    from core.claude_master import HOSTS, claude_login
    from core.planning_cli import cli_process

    # Claude has no separate refresh RPC. Only a stale login reaches this tool-free call.
    args = ["-p", "--safe-mode", "--tools", "", "--strict-mcp-config", "--no-session-persistence",
            "--disable-slash-commands", "--permission-mode", "dontAsk", "--output-format", "json"]
    if model:
        args.extend(["--model", model])
    async with cli_process(client.executable, HOSTS, args, claude_login) as proc:
        raw, _ = await proc.communicate(b"Reply only OK.")
        if proc.returncode or load_document(raw).get("is_error") is not False:
            raise WorkerLoginRequired(client.engine)


@contextmanager
def renewal_lock(path: Path, deadline: float) -> Generator[None, None, None]:
    with ExitStack() as stack:
        while True:
            if check := cancellation_check.get():
                check()
            if time.monotonic() >= deadline:
                raise TimeoutError("Worker renewal timeout")
            try:
                stack.enter_context(locked(path, wait=False))
                break
            except ResourceBusy:
                time.sleep(0.1)
        yield


def recover(client: SharedLogin, before: tuple[int, int, int], model: str | None, deadline: float) -> None:
    engine, login = client.engine, client.login
    try:
        lock = private_state_dir() / f"{engine}-worker-renew.lock"
        with renewal_lock(lock, deadline):
            if login != login_path(engine) or not private_login(login):
                raise WorkerLoginRequired(engine)
            # Another worker or the user's own client may already have renewed it.
            if generation(login) != before:
                return
            marker = str(before)
            if time.time() - lock.stat().st_mtime < 30 and lock.read_text() == marker:
                raise WorkerLoginRequired(engine)
            _ = lock.write_text(marker)
            # Keep the account RPC off any event loop hosting this synchronous worker.
            def invoke() -> None:
                asyncio.run(asyncio.wait_for(renew(client, model), min(45, deadline - time.monotonic())))

            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(invoke).result()
            finally:
                os.utime(lock)
            if not private_login(login) or generation(login) == before:
                raise WorkerLoginRequired(engine)
    except (OSError, ValueError, KeyError, asyncio.TimeoutError, asyncio.IncompleteReadError) as exc:
        raise WorkerLoginRequired(engine) from exc
