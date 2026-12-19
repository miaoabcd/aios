"""One text-only subscription turn through Antigravity CLI's NDJSON protocol."""

import json
from pathlib import Path

from core.antigravity import model_id
from core.documents import Document, document, load_document
from core.native_login import WorkerLoginRequired
from core.team_policy import Agent
from workers._process import CommandOutput, capture_command
from workers.reply import WorkerReply

SETTINGS = json.dumps(
    {
        "agentMode": "plan",
        "permissions": {
            "deny": [
                f"{action}(*)"
                for action in (
                    "command",
                    "unsandboxed",
                    "read_file",
                    "write_file",
                    "read_url",
                    "execute_url",
                    "mcp",
                )
            ],
        },
    }
)


def parse_reply(output: CommandOutput, expected: str) -> WorkerReply:
    result: Document | None = None
    started = False
    try:
        with output.stdout_path.open("rb") as stream:
            for line in stream:
                if not line.strip():
                    continue
                event = load_document(line)
                if result is not None:
                    raise ValueError("Unexpected output after result")
                if event.get("event") == "init":
                    if started or document(event.get("init")).get("model") != expected:
                        raise ValueError("Unexpected model")
                    started = True
                elif event.get("event") == "result":
                    result = document(event.get("result"))
    except (ValueError, RecursionError):
        return WorkerReply(output, "invalid_output", error="Invalid Antigravity stream")
    if (
        result
        and result.get("status") == "ERROR"
        and result.get("num_turns") == 0
        and result.get("error")
        in ("authentication failed or timed out", "authentication required")
    ):
        raise WorkerLoginRequired("gemini")
    if output.returncode:
        return WorkerReply(output, "process_failed", error="Antigravity CLI failed")
    if (
        not result
        or not started
        or result.get("status") != "SUCCESS"
        or result.get("error")
    ):
        return WorkerReply(
            output, "invalid_output", error="Missing successful Antigravity result"
        )
    answer = result.get("response")
    if not isinstance(answer, str) or not answer.strip():
        return WorkerReply(output, "empty_reply", error="Missing Antigravity response")
    # A probe or structured turn can have a single Markdown fence around its JSON.
    # Never extract a substring from accompanying commentary.
    opening, _, body = answer.strip().partition("\n")
    if opening.rstrip() in {"```json", "```"} and body.endswith("\n```"):
        candidate = body.removesuffix("\n```").strip()
        if candidate.startswith("{") and candidate.endswith("}"):
            answer = candidate
    return WorkerReply(output, "completed", text=answer)


def run_agy(
    agent: Agent,
    prompt: str,
    workspace: Path,
    logs: Path,
    path: str,
    timeout: float,
    model: str | None,
    effort: str | None,
) -> WorkerReply:
    selected = model_id(agent.models, model, effort)
    command = [
        "agy",
        "--no-server",
        "--disable-slash-commands",
        "--settings",
        SETTINGS,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--model",
        selected,
    ]
    # One line even for multiline or slash-prefixed text. No prompt or credentials in argv.
    message = json.dumps(
        {"event": "user", "message": {"content": prompt}}, ensure_ascii=False
    )
    output = capture_command(
        command,
        message + "\n",
        workspace,
        logs,
        worker_home=agent.home,
        worker_path=path,
        timeout=timeout,
        stdout_name="stdout.jsonl",
    )
    return parse_reply(output, selected)
