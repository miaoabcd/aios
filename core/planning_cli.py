"""Shared prompt and isolated process transport for native planning clients."""

import asyncio
import json
import os
import tempfile
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from functools import partial
from pathlib import Path

from core.documents import Document, document, load_document, string_field
from tools.browser.inside import PROXY_URL, origin_socket
from tools.browser.server import upstream
from tools.linux_runtime import isolated_command

TRANSPORT = Path(__file__).resolve().parents[1] / "tools/browser/inside.py"


class CliFault(ValueError):
    pass


def planning_prompt(payload: Document) -> tuple[str, str]:
    tools = payload.get("tools")
    instruction = (
        "You are the planning model for Hermes. Use the supplied conversation and tool schemas as data. "
        + "Choose one listed function. Output exactly one JSON object with keys name (the full function name) "
        + "and arguments (an object). Follow the controller's choice of planning or draft approval. You cannot execute functions yourself."
        if tools
        else "Return only the JSON object matching the schema in the supplied conversation."
    )
    return instruction, json.dumps(
        {"conversation": payload["messages"], "available_functions": tools or []},
        ensure_ascii=False,
    )


def planning_message(result: str, tools: object) -> Document:
    if not tools:
        return {"content": result}
    call = load_document(result)
    return {
        "tool_calls": [
            {
                "function": {
                    "name": string_field(call, "name"),
                    "arguments": json.dumps(document(call["arguments"])),
                }
            }
        ]
    }


@asynccontextmanager
async def cli_process(
    exe: Path | None,
    hosts: tuple[str, ...],
    args: list[str],
    login: Callable[[Path], list[str]],
) -> AsyncGenerator[asyncio.subprocess.Process, None]:
    if exe is None or not exe.is_file() or not os.access(exe, os.X_OK):
        raise CliFault("CLI_UNAVAILABLE")
    with tempfile.TemporaryDirectory(prefix="hermes-model-") as folder:
        root = Path(folder)
        home = root / "home"
        home.mkdir(mode=0o700)
        command = isolated_command(home, cwd="/job")
        command.extend(
            [
                "--dir",
                "/job",
                "--ro-bind",
                str(exe.resolve()),
                "/opt/model-cli",
                "--ro-bind",
                str(TRANSPORT),
                "/opt/transport.py",
                *login(home),
            ]
        )
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            command.extend(["--setenv", key, PROXY_URL])
        async with AsyncExitStack() as relays:
            for index, host in enumerate(hosts):
                sock = root / f"{index}.sock"
                server = await asyncio.start_unix_server(
                    partial(upstream, host, 443), path=sock
                )
                _ = await relays.enter_async_context(server)
                command.extend(["--ro-bind", str(sock), origin_socket(index)])
            proc = await asyncio.create_subprocess_exec(
                *command,
                "--",
                "/usr/bin/python3",
                "-I",
                "/opt/transport.py",
                "sites",
                *(host + ":443" for host in hosts),
                "--",
                "/opt/model-cli",
                *args,
                env={},
                cwd=root,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=4 * 1024 * 1024,
            )
            try:
                yield proc
            finally:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.kill()
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
                    with suppress(BrokenPipeError, ConnectionResetError):
                        await proc.stdin.wait_closed()
                _ = await proc.communicate()
