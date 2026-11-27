"""Capture a single Codex CLI run inside a preconfigured Linux worker runtime."""

import os
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .result_parser import CodexTurn, parse_codex_turn


CaptureStatus = Literal["pending_verification", "process_failed", "empty_output"]


@dataclass(frozen=True)
class CodexCapture:
    capture_status: CaptureStatus
    returncode: int
    stdout_path: Path
    stderr_path: Path

    def parse_turn(self) -> CodexTurn:
        """Read the saved stdout and extract the answer from a successful CLI turn."""
        with self.stdout_path.open("rb") as lines:
            return parse_codex_turn(lines, returncode=self.returncode)


def run_codex(
    prompt: str,
    workspace: Path,
    log_root: Path,
    *,
    worker_home: Path,
    worker_path: str,
    timeout: float = 1800,
) -> CodexCapture:
    """Run synchronously and save raw output in a private directory per attempt.

    The caller provides an isolated workspace, a dedicated CLI home and a PATH
    of trusted installation directories. A timeout raises subprocess.TimeoutExpired.
    Use capture.parse_turn() for the CLI result, then verify the artifacts separately.
    """
    workspace = Path(workspace).resolve(strict=True)
    worker_home = Path(worker_home).resolve(strict=True)
    log_root = Path(log_root).resolve()
    if log_root.is_relative_to(workspace) or worker_home.is_relative_to(workspace):
        raise ValueError("Keep the log root and worker home outside the task workspace")
    for directory in worker_path.split(os.pathsep):
        path = Path(directory)
        if not path.is_absolute() or path.resolve().is_relative_to(workspace):
            raise ValueError("Worker PATH entries must be absolute and outside the task workspace")

    log_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix="codex-", dir=log_root))
    stdout_path = attempt / "stdout.jsonl"
    stderr_path = attempt / "stderr.log"
    command = [
        "codex", "--ask-for-approval", "never", "exec",
        "--ephemeral", "--skip-git-repo-check", "--ignore-user-config",
        "--sandbox", "workspace-write", "--json", "-",
    ]
    env = {"HOME": str(worker_home), "PATH": worker_path, "LANG": "C.UTF-8"}
    with stdout_path.open("x+b") as stdout, stderr_path.open("xb") as stderr:
        with subprocess.Popen(
            command, cwd=workspace, env=env, stdin=subprocess.PIPE,
            stdout=stdout, stderr=stderr, start_new_session=True,
        ) as process:
            try:
                process.communicate(prompt.encode("utf-8"), timeout=timeout)
            except BaseException:
                # The CLI can start tools of its own. Stop its process group too.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise

        status: CaptureStatus
        if process.returncode != 0:
            status = "process_failed"
        else:
            stdout.seek(0)
            has_output = any(chunk.strip() for chunk in iter(lambda: stdout.read(65536), b""))
            status = "pending_verification" if has_output else "empty_output"
    return CodexCapture(status, process.returncode, stdout_path, stderr_path)
