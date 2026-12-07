"""Run inside the isolated network with the configured local site and HTTPS CONNECT destinations."""

import asyncio
import http.server
import os
import socketserver
import sys
import threading
from functools import partial

PROXY_PORT = 8788
PROXY_URL = f"http://127.0.0.1:{PROXY_PORT}"


def origin_socket(index: int) -> str:
    return f"/run/origin-{index}.sock"


async def copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    finally:
        if writer.can_write_eof() and not writer.is_closing():
            writer.write_eof()


async def tunnel(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    sockets: dict[bytes, str],
) -> None:
    try:
        headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 8)
        parts = headers.split(b"\r\n", 1)[0].split()
        if len(parts) != 3 or parts[0] != b"CONNECT" or parts[1].lower() not in sockets:
            writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        remote_reader, remote_writer = await asyncio.open_unix_connection(
            sockets[parts[1].lower()]
        )
        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            _ = await asyncio.gather(
                copy(reader, remote_writer), copy(remote_reader, writer)
            )
        finally:
            remote_writer.close()
    except (
        OSError,
        ValueError,
        asyncio.TimeoutError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
    ):
        pass
    finally:
        writer.close()


async def main() -> int:
    destination, *command = sys.argv[1:]
    if destination.startswith("local:"):

        async def forward(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                peer, upstream = await asyncio.open_unix_connection("/run/origin.sock")
                try:
                    _ = await asyncio.gather(copy(reader, upstream), copy(peer, writer))
                finally:
                    upstream.close()
            finally:
                writer.close()

        _ = await asyncio.start_server(
            forward, "127.0.0.1", int(destination.removeprefix("local:"))
        )
    elif destination == "sites":
        split = command.index("--")
        routes, command = command[:split], command[split + 1 :]
        if "fixture" in routes:
            routes.remove("fixture")
            start_fixture()
        if routes:
            sockets = {
                route.lower().encode("ascii"): origin_socket(i)
                for i, route in enumerate(routes)
            }
            _ = await asyncio.start_server(
                partial(tunnel, sockets=sockets), "127.0.0.1", PROXY_PORT
            )
    else:
        raise ValueError("Unknown browser transport")
    process = await asyncio.create_subprocess_exec(*command, env=os.environ.copy())
    return await process.wait()


def start_fixture() -> None:

    class Site(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads: bool = True

    site = Site(
        ("127.0.0.1", 8787),
        partial(http.server.SimpleHTTPRequestHandler, directory="/site"),
    )
    threading.Thread(target=site.serve_forever, daemon=True).start()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
