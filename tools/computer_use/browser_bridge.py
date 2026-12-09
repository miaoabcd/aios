"""Open project-scoped browser pages requested by the XFCE preferred application."""

import asyncio
import os
import signal
import socket
import sys
from contextlib import AsyncExitStack, suppress
from datetime import timedelta
from pathlib import Path

from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from mcp import ClientSession, McpError, StdioServerParameters
from mcp.client.stdio import stdio_client

from core.project_permissions import session_permissions
from tools.browser.server import (
    browser_arguments,
    effective_sites,
    permitted_navigation,
)
from tools.linux_runtime import isolated_command, socket_directory

from .xfce_browser import SOCKET_NAME


async def serve(home: Path, arguments: list[str]) -> None:
    # The desktop owns its preferences. Write them with only its sandbox authority.
    helper = Path(__file__).with_name("xfce_browser.py").resolve()
    installer = await asyncio.create_subprocess_exec(
        *isolated_command(home),
        "--ro-bind",
        str(helper),
        "/helper.py",
        "--",
        "/usr/bin/python3",
        "-I",
        "/helper.py",
        "--install",
    )
    if await installer.wait():
        raise RuntimeError("Unable to install the XFCE browser helper")
    address = home / SOCKET_NAME
    address.unlink(missing_ok=True)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", *arguments],
        env={
            **{
                k: os.environ[k]
                for k in ("HOME", "LANG", "AIOS_STATE_DIR")
                if k in os.environ
            },
            "PATH": os.environ.get("AIOS_BROWSER_PATH", os.environ["PATH"]),
        },
    )
    loop = asyncio.get_running_loop()
    browser = browser_arguments(arguments[1:])
    with (
        session_permissions(
            browser.permission_root or browser.resource_root, browser.permission_project
        ) as permissions,
        socket_directory(home) as socket_dir,
        socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener,
    ):
        sites = effective_sites(browser, permissions)
        origins = sites.allowed
        listener.bind(str(socket_dir / address.name))
        listener.listen(4)
        listener.setblocking(False)
        try:
            async with AsyncExitStack() as context:
                client = None
                while True:
                    peer = (await loop.sock_accept(listener))[0]
                    with peer:
                        try:
                            packet = await asyncio.wait_for(
                                loop.sock_recv(peer, 8193), 2
                            )
                            if not packet or len(packet) > 8192:
                                continue
                            url = (
                                origins[0] + "/"
                                if origins and packet == b"\n"
                                else packet.decode()
                            )
                            if not await permitted_navigation(url, origins, sites.public_web):
                                await loop.sock_sendall(peer, b"denied")
                                continue
                            if client is None:
                                pipes = await context.enter_async_context(
                                    stdio_client(params)
                                )
                                client = await context.enter_async_context(
                                    ClientSession(
                                        *pipes,
                                        read_timeout_seconds=timedelta(seconds=18),
                                    )
                                )
                                _ = await client.initialize()
                            result = await client.call_tool(
                                "browser_navigate", {"url": url}
                            )
                            await loop.sock_sendall(
                                peer, b"denied" if result.isError else b"ok"
                            )
                        except (
                            McpError,
                            BrokenResourceError,
                            ClosedResourceError,
                            EndOfStream,
                        ):
                            client = None
                            await context.aclose()
                            with suppress(OSError):
                                await loop.sock_sendall(peer, b"denied")
                        except (UnicodeError, OSError, asyncio.TimeoutError):
                            continue
        finally:
            address.unlink(missing_ok=True)


async def main() -> None:
    home, *arguments = sys.argv[1:]
    task = asyncio.create_task(serve(Path(home), arguments))
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    with suppress(asyncio.CancelledError):
        await task


if __name__ == "__main__":
    asyncio.run(main())
