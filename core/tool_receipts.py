"""Record observations at trusted GUI brokers, outside the native worker mount."""

import hashlib
import json
from pathlib import Path

from core.documents import Document, load_document
from workers.mcp import StdioTool


def record(path: Path | None, operation: str, content: bytes) -> None:
    if path is None:
        return
    entry = {"operation": operation, "sha256": hashlib.sha256(content).hexdigest()}
    with path.open("a", encoding="utf-8") as stream:
        _ = stream.write(json.dumps(entry) + "\n")


def audited(tool: StdioTool, path: Path) -> StdioTool:
    return StdioTool(tool.command, (*tool.args, "--audit-file", str(path)), tool.env)


def observations(path: Path, resource: str) -> list[Document]:
    entries = (
        [load_document(line) for line in path.read_bytes().splitlines()]
        if path.is_file()
        else []
    )
    required = (
        ("browser_snapshot", "browser_take_screenshot")
        if resource.startswith("browser")
        else ("screenshot",)
    )
    if not any(e.get("operation") in required for e in entries):
        raise ValueError("Missing independently recorded GUI observation")
    return entries
