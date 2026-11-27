"""A short-lived controller socket exposing exactly one preconfigured stdio service."""

import socket
import socketserver
import subprocess
import threading
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from typing_extensions import override


@contextmanager
def serve_local(server: socketserver.BaseServer) -> Generator[None, None, None]:
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    with server:
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def stdio_socket(
    address: Path,
    argv: Sequence[str],
    env: Mapping[str, str],
    cwd: Path,
    timeout: float,
) -> Generator[None, None, None]:
    class Broker(socketserver.StreamRequestHandler):
        @override
        def handle(self) -> None:
            fd = cast(socket.socket, self.connection).fileno()
            _ = subprocess.run(
                argv,
                cwd=cwd,
                stdin=fd,
                stdout=fd,
                stderr=None,
                env=env,
                timeout=timeout,
                check=False,
            )

    relay = socketserver.ThreadingUnixStreamServer(str(address), Broker)
    # Wait for the child to release its GUI resource before admitting the next turn.
    relay.daemon_threads = False
    with serve_local(relay):
        yield
