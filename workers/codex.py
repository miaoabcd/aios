"""Capture a single Codex CLI run inside a preconfigured Linux worker runtime."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ._process import capture_command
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
    command = [
        "codex", "--ask-for-approval", "never", "exec",
        "--ephemeral", "--skip-git-repo-check", "--ignore-user-config",
        "--sandbox", "workspace-write", "--json", "-",
    ]
    output = capture_command(
        command, prompt, workspace, log_root, worker_home=worker_home,
        worker_path=worker_path, timeout=timeout, stdout_name="stdout.jsonl",
    )
    status: CaptureStatus
    if output.returncode != 0:
        status = "process_failed"
    else:
        with output.stdout_path.open("rb") as stdout:
            has_output = any(chunk.strip() for chunk in iter(lambda: stdout.read(65536), b""))
        status = "pending_verification" if has_output else "empty_output"
    return CodexCapture(status, output.returncode, output.stdout_path, output.stderr_path)
