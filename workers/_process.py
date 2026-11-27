"""Subprocess capture for the configured Linux worker runtimes."""

import os
import signal
import subprocess
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from core.cancellation import cancellation_check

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
