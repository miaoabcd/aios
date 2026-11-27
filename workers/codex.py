"""Capture a single Codex CLI run inside a preconfigured Linux worker runtime."""

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ._process import CommandOutput, capture_command
from .reply import WorkerReply, review_prompt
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
    read_only: bool = False,
) -> CodexCapture:
    """Run synchronously and save raw output in a private directory per attempt.

    The caller provides an isolated workspace, a dedicated CLI home and a PATH
    of trusted installation directories. A timeout raises subprocess.TimeoutExpired.
    Use capture.parse_turn() for the CLI result, then verify the artifacts separately.
    """
    restrictions = [
        "--ignore-rules", "--disable", "shell_tool", "--disable", "unified_exec",
        "--disable", "apps", "--disable", "plugins", "-c", 'web_search="disabled"',
    ] if read_only else []
    command = [
        "codex", "--ask-for-approval", "never", "exec",
        "--ephemeral", "--skip-git-repo-check", "--ignore-user-config",
        *restrictions, "--sandbox", "read-only" if read_only else "workspace-write", "--json", "-",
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


def run_codex_review(
    materials: str, log_root: Path, *, worker_home: Path, worker_path: str, timeout: float = 1800,
) -> WorkerReply:
    """Review the evidence from stdin in a fresh directory with a read-only sandbox."""
    with tempfile.TemporaryDirectory(prefix="codex-review-") as directory:
        capture = run_codex(review_prompt(materials), Path(directory), log_root, worker_home=worker_home,
                            worker_path=worker_path, timeout=timeout, read_only=True)
    turn = capture.parse_turn()
    output = CommandOutput(capture.returncode, capture.stdout_path, capture.stderr_path)
    return WorkerReply(output, "review_received" if turn.status == "completed" else turn.status,
                       turn.final_message, turn.error)
