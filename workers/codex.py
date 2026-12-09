"""Capture a single Codex CLI run inside a preconfigured Linux worker runtime."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ._process import CommandOutput, capture_command, engineering_runtime
from .mcp import StdioTool, cli_tool_args
from .reply import WorkerReply, review_prompt
from .result_parser import CodexTurn, parse_codex_turn
from .session import NativeSession, turn_workspace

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
    session: NativeSession | None = None,
    servers: Mapping[str, StdioTool] | None = None, model: str | None = None, effort: str | None = None,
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
    with engineering_runtime(
        "codex", worker_home, workspace, worker_path, servers, timeout, read_only
    ) as bound:
        command = [
            "codex",
            "--ask-for-approval",
            "never",
            "exec",
            *(["--ephemeral"] if session is None else []),
            "--skip-git-repo-check",
            "--ignore-user-config",
            *(["--model", model] if model else []),
            *(["-c", f'model_reasoning_effort="{effort}"'] if effort else []),
            *restrictions,
            *cli_tool_args("codex", bound),
            "--sandbox",
            "read-only" if read_only else "workspace-write",
            "--json",
            *(["resume", session.previous] if session and session.previous else []),
            "-",
        ]
        output = capture_command(
            command,
            prompt,
            workspace,
            log_root,
            worker_home=worker_home,
            worker_path=worker_path,
            timeout=timeout,
            stdout_name="stdout.jsonl",
        )
    status: CaptureStatus
    if output.returncode != 0:
        status = "process_failed"
    else:
        with output.stdout_path.open("rb") as stdout:
            has_output = any(chunk.strip() for chunk in iter(lambda: stdout.read(65536), b""))
        status = "pending_verification" if has_output else "empty_output"
    capture = CodexCapture(status, output.returncode, output.stdout_path, output.stderr_path)
    if session is not None and capture.parse_turn().status == "completed":
        session.completed_codex(output.stdout_path)
    return capture


def run_codex_review(
    materials: str, log_root: Path, *, worker_home: Path, worker_path: str, timeout: float = 1800,
    session: NativeSession | None = None, model: str | None = None, effort: str | None = None,
) -> WorkerReply:
    """Review the evidence from stdin in a fresh directory with a read-only sandbox."""
    with turn_workspace(session) as directory:
        capture = run_codex(review_prompt(materials), Path(directory), log_root, worker_home=worker_home,
                            worker_path=worker_path, timeout=timeout, read_only=True, session=session, model=model, effort=effort)
    turn = capture.parse_turn()
    output = CommandOutput(capture.returncode, capture.stdout_path, capture.stderr_path)
    return WorkerReply(output, "review_received" if turn.status == "completed" else turn.status,
                       turn.final_message, turn.error)
