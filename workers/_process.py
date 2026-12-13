"""Subprocess capture for the configured Linux worker runtimes."""

import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from core.cancellation import cancellation_check
from core.native_login import WorkerLoginRequired
from workers.login_retry import active_login, expired, generation, recover
from workers.mcp import StdioTool

command_wrapper = ContextVar[Callable[[list[str]], list[str]] | None](
    "command_wrapper", default=None
)


@dataclass(frozen=True)
class CommandOutput:
    returncode: int
    stdout_path: Path
    stderr_path: Path


def capture_command(
    command: list[str],
    prompt: str,
    workspace: Path,
    log_root: Path,
    *,
    worker_home: Path,
    worker_path: str,
    timeout: float,
    stdout_name: str,
) -> CommandOutput:
    client = active_login.get()
    before = generation(client.login) if client else None
    deadline = time.monotonic() + timeout

    def run(seconds: float) -> CommandOutput:
        return _capture(command, prompt, workspace, log_root, worker_home, worker_path, seconds, stdout_name)

    output = run(timeout)
    if (not client or not before or not expired(client.engine, output.stdout_path)
            or any(path.exists() for path in client.audits)):
        return output
    model = command[command.index("--model") + 1] if "--model" in command else None
    recover(client, before, model, deadline)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise WorkerLoginRequired(client.engine)
    retry = run(remaining)
    if expired(client.engine, retry.stdout_path) and not any(path.exists() for path in client.audits):
        raise WorkerLoginRequired(client.engine)
    return retry


def _capture(command: list[str], prompt: str, workspace: Path, log_root: Path, worker_home: Path,
             worker_path: str, timeout: float, stdout_name: str) -> CommandOutput:
    workspace = Path(workspace).resolve(strict=True)
    worker_home = Path(worker_home).resolve(strict=True)
    log_root = Path(log_root).resolve()
    if log_root.is_relative_to(workspace) or worker_home.is_relative_to(workspace):
        raise ValueError("Keep the log root and worker home outside the task workspace")
    for directory in worker_path.split(os.pathsep):
        path = Path(directory)
        if not path.is_absolute() or path.resolve().is_relative_to(workspace):
            raise ValueError(
                "Worker PATH entries must be absolute and outside the task workspace"
            )

    log_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix=f"{Path(command[0]).name}-", dir=log_root))
    stdout_path = attempt / stdout_name
    stderr_path = attempt / "stderr.log"
    env = {"HOME": str(worker_home), "PATH": worker_path, "LANG": "C.UTF-8"}
    check = cancellation_check.get()
    if check is not None:
        check()
    wrap = command_wrapper.get()
    if wrap is not None:
        command = wrap(command)
    with (
        stdout_path.open("xb") as stdout,
        stderr_path.open("xb") as stderr,
        subprocess.Popen(
            command,
            cwd=workspace,
            env=env,
            stdin=subprocess.PIPE,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        ) as process,
        ThreadPoolExecutor(max_workers=1) as io,
    ):
        try:
            data = prompt.encode("utf-8")
            if check is None:
                _ = process.communicate(data, timeout=timeout)
            else:
                # Keep a single communicate call so polling cannot interrupt a partially written prompt.
                communication = io.submit(process.communicate, data, timeout)
                while not wait([communication], timeout=0.25).done:
                    check()
                _ = communication.result()
        except BaseException:
            # The CLI can start tools of its own. Stop its process group too.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise
    return CommandOutput(process.returncode, stdout_path, stderr_path)


@contextmanager
def engineering_runtime(
    engine: Literal["codex", "claude"],
    home: Path,
    workspace: Path,
    path: str,
    servers: Mapping[str, StdioTool] | None,
    timeout: float,
    read_only: bool,
) -> Generator[Mapping[str, StdioTool] | None, None, None]:
    if command_wrapper.get() is not None:
        yield servers
        return
    from core.team_policy import Agent
    from workers.native_runtime import native_runtime

    agent = Agent.model_validate(
        {
            "engine": engine,
            "home": home,
            "roles": ["reviewer" if read_only else "engineer"],
            "model_origin": os.environ.get("AIOS_" + engine.upper() + "_MODEL_ORIGIN"),
        }
    )
    with native_runtime(
        agent,
        workspace,
        path,
        servers,
        timeout,
        preserve_paths=True,
        writable=not read_only,
    ) as (wrap, bound):
        token = command_wrapper.set(wrap)
        try:
            yield bound
        finally:
            command_wrapper.reset(token)
