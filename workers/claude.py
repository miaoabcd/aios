"""Run Claude Code edits and tool-free reviews inside configured Linux runtimes."""

import tempfile
from pathlib import Path
from typing import Literal

from core.documents import is_document, load_json

from ._process import CommandOutput, capture_command
from .reply import WorkerReply, review_prompt

ClaudeReview = WorkerReply


def parse_claude_review(output: CommandOutput) -> ClaudeReview:
    """Extract the review from the final JSON envelope of a finished CLI process."""
    return _parse_claude_reply(output, "review_received")


def _parse_claude_reply(
    output: CommandOutput, success: Literal["completed", "review_received"],
) -> WorkerReply:
    if output.returncode != 0:
        return WorkerReply(output, "process_failed", error=f"Claude exited with code {output.returncode}")
    raw = output.stdout_path.read_bytes()
    if not raw.strip():
        return WorkerReply(output, "empty_reply", error="Claude produced no output")
    try:
        reply = load_json(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return WorkerReply(output, "invalid_output", error="Invalid UTF-8 or JSON in Claude output")

    if not is_document(reply) or reply.get("type") != "result":
        return WorkerReply(output, "invalid_output", error="Expected a Claude result envelope")
    subtype = reply.get("subtype")
    is_error = reply.get("is_error")
    if not isinstance(subtype, str) or not isinstance(is_error, bool):
        return WorkerReply(output, "invalid_output", error="Invalid or missing Claude result status")
    text = reply.get("result")
    if is_error or subtype != "success":
        detail = text if isinstance(text, str) and text.strip() else subtype
        return WorkerReply(output, "model_error", error=detail)
    if not isinstance(text, str):
        return WorkerReply(output, "invalid_output", error="Claude result must contain a string")
    if not text.strip():
        return WorkerReply(output, "empty_reply", error="Claude returned a blank reply")
    return WorkerReply(output, success, text=text)


def run_claude(
    prompt: str, workspace: Path, log_root: Path, *, worker_home: Path,
    worker_path: str, timeout: float = 1800, read_only: bool = False,
) -> WorkerReply:
    """Edit existing task files or produce a tool-free reply in the supplied workspace."""
    tools = ["--tools", ""] if read_only else [
        "--tools", "Read,Edit", "--permission-mode", "acceptEdits", "--permission-prompts", "none",
    ]
    command = ["claude", "-p", "--safe-mode", *tools, "--strict-mcp-config",
               "--disable-slash-commands", "--no-session-persistence", "--output-format", "json"]
    output = capture_command(command, prompt, workspace, log_root, worker_home=worker_home,
                             worker_path=worker_path, timeout=timeout, stdout_name="stdout.json")
    return _parse_claude_reply(output, "review_received" if read_only else "completed")


def run_claude_review(
    materials: str,
    log_root: Path,
    *,
    worker_home: Path,
    worker_path: str,
    timeout: float = 1800,
) -> ClaudeReview:
    """Review supplied patch/test evidence on stdin in a pre-isolated Linux runtime.

    The reviewer starts in an empty directory and has no model tools. The caller
    supplies a trusted CLI PATH and dedicated authenticated home. On timeout the
    subprocess group is stopped and subprocess.TimeoutExpired propagates.
    """
    with tempfile.TemporaryDirectory(prefix="claude-review-") as directory:
        return run_claude(review_prompt(materials), Path(directory), log_root, worker_home=worker_home,
                          worker_path=worker_path, timeout=timeout, read_only=True)
