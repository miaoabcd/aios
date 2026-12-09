"""Run Claude Code edits and tool-free reviews inside configured Linux runtimes."""

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from core.documents import is_document, load_json, string_field

from ._process import CommandOutput, capture_command, engineering_runtime
from .mcp import StdioTool, cli_tool_args
from .reply import WorkerReply, review_prompt
from .session import NativeSession, turn_workspace

ClaudeReview = WorkerReply
MAX_CLAUDE_RECEIPT_BYTES = 40 * 1024 * 1024


def parse_claude_review(output: CommandOutput) -> ClaudeReview:
    """Extract the review from the final JSON envelope of a finished CLI process."""
    return _parse_claude_reply(output, "review_received")


def _parse_claude_reply(
    output: CommandOutput, success: Literal["completed", "review_received"],
    *, structured: bool = False, session: NativeSession | None = None,
) -> WorkerReply:
    if output.returncode != 0:
        return WorkerReply(output, "process_failed", error=f"Claude exited with code {output.returncode}")
    with output.stdout_path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > MAX_CLAUDE_RECEIPT_BYTES:
            return WorkerReply(output, "invalid_output", error="Claude result envelope exceeds 40 MiB")
        raw = stream.read(size + 1)
    if len(raw) != size:
        return WorkerReply(output, "invalid_output", error="Claude result changed while reading")
    if not raw or raw.isspace():
        return WorkerReply(output, "empty_reply", error="Claude produced no output")
    try:
        decoded = raw.decode("utf-8")
        del raw
        reply = load_json(decoded)
        del decoded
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
    if structured:
        data = reply.get("structured_output")
        if not is_document(data):
            return WorkerReply(output, "invalid_output", error="Missing Claude structured output")
        text = json.dumps(data, ensure_ascii=False)
    if not isinstance(text, str):
        return WorkerReply(output, "invalid_output", error="Claude result must contain a string")
    if not text.strip():
        return WorkerReply(output, "empty_reply", error="Claude returned a blank reply")
    if session is not None:
        session.record_id(string_field(reply, "session_id"))
    return WorkerReply(output, success, text=text)


def run_claude(
    prompt: str, workspace: Path, log_root: Path, *, worker_home: Path,
    worker_path: str, timeout: float = 1800, read_only: bool = False, session: NativeSession | None = None,
    servers: Mapping[str, StdioTool] | None = None, model: str | None = None,
    response_schema: dict[str, object] | None = None, effort: str | None = None,
) -> WorkerReply:
    """Edit existing task files or produce a tool-free reply in the supplied workspace."""
    tools = ["--tools", ""] if read_only else [
        "--tools", "Read,Edit", "--permission-mode", "acceptEdits", "--permission-prompts", "none",
    ]
    persistence = ["--no-session-persistence"] if session is None else (["--resume", session.previous] if session.previous else [])
    with engineering_runtime(
        "claude", worker_home, workspace, worker_path, servers, timeout, read_only
    ) as bound:
        command = [
            "claude",
            "-p",
            *(["--model", model] if model else []),
            *(["--effort", effort] if effort else []),
            "--restricted" if servers else "--safe-mode",
            *tools,
            "--strict-mcp-config",
            *cli_tool_args("claude", bound),
            "--disable-slash-commands",
            *persistence,
            "--output-format",
            "json",
            *(["--json-schema", json.dumps(response_schema)] if response_schema is not None else []),
        ]
        output = capture_command(
            command,
            prompt,
            workspace,
            log_root,
            worker_home=worker_home,
            worker_path=worker_path,
            timeout=timeout,
            stdout_name="stdout.json",
        )
    return _parse_claude_reply(output, "review_received" if read_only else "completed",
                               structured=response_schema is not None, session=session)


def run_claude_review(
    materials: str,
    log_root: Path,
    *,
    worker_home: Path,
    worker_path: str,
    timeout: float = 1800,
    session: NativeSession | None = None, model: str | None = None, effort: str | None = None,
) -> ClaudeReview:
    """Review supplied patch/test evidence on stdin in a pre-isolated Linux runtime.

    The reviewer starts in an empty directory and has no model tools. The caller
    supplies a trusted CLI PATH and dedicated authenticated home. On timeout the
    subprocess group is stopped and subprocess.TimeoutExpired propagates.
    """
    with turn_workspace(session) as directory:
        return run_claude(review_prompt(materials), Path(directory), log_root, worker_home=worker_home,
                          worker_path=worker_path, timeout=timeout, read_only=True, session=session, model=model, effort=effort)
