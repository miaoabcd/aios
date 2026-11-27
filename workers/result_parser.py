"""Read the event stream from a single non-interactive Codex turn."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from core.documents import is_document, load_json


@dataclass(frozen=True)
class CodexTurn:
    """A CLI protocol result. The patch and tests still need independent verification."""

    status: Literal["completed", "incomplete", "model_error", "invalid_output", "process_failed"]
    final_message: str | None = None
    error: str | None = None


def parse_codex_turn(lines: Iterable[bytes], *, returncode: int) -> CodexTurn:
    """Parse UTF-8 JSONL one line at a time, retaining only the latest assistant message."""
    last_message = None
    completed = False
    for number, raw in enumerate(lines, start=1):
        if not raw.strip():
            continue
        try:
            event = load_json(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            return CodexTurn("invalid_output", error=f"Invalid UTF-8 or JSON at line {number}")
        if not is_document(event):
            return CodexTurn("invalid_output", error=f"Missing event type at line {number}")
        kind = event.get("type")
        if not isinstance(kind, str):
            return CodexTurn("invalid_output", error=f"Missing event type at line {number}")
        if kind in ("turn.failed", "error"):
            detail = event if kind == "error" else event.get("error")
            reason = detail.get("message") if is_document(detail) else None
            return CodexTurn("model_error", error=reason if isinstance(reason, str) else kind)
        if completed:
            return CodexTurn("invalid_output", error=f"Event after turn.completed at line {number}")
        if kind == "turn.completed":
            completed = True
        elif kind == "turn.started":
            last_message = None
        elif kind == "item.completed":
            item = event.get("item")
            if not is_document(item) or not isinstance(item.get("type"), str):
                return CodexTurn("invalid_output", error=f"Invalid completed item at line {number}")
            if item["type"] == "agent_message":
                last_message = item.get("text")
                if not isinstance(last_message, str):
                    return CodexTurn("invalid_output", error=f"Invalid agent message at line {number}")

    if returncode != 0:
        return CodexTurn("process_failed", error=f"Codex exited with code {returncode}")
    if not completed:
        return CodexTurn("incomplete", error="Missing turn.completed")
    if not last_message or not last_message.strip():
        return CodexTurn("incomplete", error="Missing final assistant message")
    return CodexTurn("completed", final_message=last_message)
