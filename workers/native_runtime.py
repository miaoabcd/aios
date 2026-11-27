"""Expose a single native client, its own HOME, and explicitly bound transports."""

import ipaddress
import os
import selectors
import shutil
import socket
import socketserver
import tempfile
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from typing_extensions import override

from core.emergency import state_dir
from core.team_policy import Agent
from core.vault_keys import vault_directory
from tools.linux_runtime import isolated_command
from tools.stdio_binding import serve_local, stdio_socket
from workers.mcp import StdioTool

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def native_runtime(
    agent: Agent,
    workspace: Path,
    path: str,
    tools: Mapping[str, StdioTool] | None,
    timeout: float,
    *,
    preserve_paths: bool = False,
    writable: bool = False,
) -> Generator[
    tuple[Callable[[list[str]], list[str]], dict[str, StdioTool]], None, None
]:
    native = shutil.which(agent.engine, path=path)
    if not native:
        raise ValueError("Native executable missing: " + agent.engine)
    exe = Path(native).resolve(strict=True)
    inside = str(workspace.resolve()) if preserve_paths else "/job/" + workspace.name
    args = isolated_command(agent.home, cwd=inside)
    if preserve_paths:
        home = str(agent.home.resolve())
        args += ["--bind", home, home, "--setenv", "HOME", home]
    args += [
        "--bind" if writable else "--ro-bind",
        str(workspace),
        inside,
        "--dir",
        "/opt/bin",
        "--setenv",
        "PATH",
        "/opt/bin:/usr/bin:/bin",
    ]
    with exe.open("rb") as stream:
        header = stream.read(200).split(b"\n", 1)[0]
    entry = "/opt/bin/" + agent.engine
    if b"node" in header and header.startswith(b"#!"):
        package = next(
            (parent for parent in exe.parents if (parent / "package.json").is_file()),
            None,
        )
        node = shutil.which("node", path=path)
        if package is None or node is None:
            raise ValueError("Incomplete native Node installation")
        args += [
            "--ro-bind",
            str(package),
            "/opt/package",
            "--ro-bind",
            str(Path(node).resolve()),
            "/opt/bin/node",
            "--symlink",
            "/opt/package/" + str(exe.relative_to(package)),
            entry,
        ]
        runner = [entry]
    else:
        args += ["--ro-bind", str(exe), entry]
        runner = (
            ["/usr/bin/python3", entry]
            if header.startswith(b"#!") and b"python" in header
            else [entry]
        )
    if header.startswith(b"#!") and b"python" in header:
        interpreter_path = Path(os.fsdecode(header[2:].strip().split()[0]))
        environment = interpreter_path.parent.parent
        if interpreter_path.is_absolute() and (environment / "pyvenv.cfg").is_file():
            args += ["--ro-bind", str(environment), "/opt/worker-venv"]
            runner = ["/opt/worker-venv/bin/python", entry]
    if agent.engine == "gemini":
        args += ["--ro-bind", str(ROOT / "tools/native_env.py"), "/opt/native-env.py"]
        runner = [
            "/usr/bin/python3",
            "-I",
            "/opt/native-env.py",
            agent.model_origin or "",
            *runner,
        ]
    policy = ROOT / "config/gemini-readonly.toml"
    args += ["--ro-bind", str(policy), "/opt/gemini-policy.toml"]
    with (
        tempfile.TemporaryDirectory(prefix="team-io-") as directory,
        ExitStack() as stack,
    ):
        sockets = Path(directory)
        wrapped: dict[str, StdioTool] = {}
        for idx, (name, tool) in enumerate((tools or {}).items()):
            address = sockets / str(idx)
            _ = stack.enter_context(
                stdio_socket(
                    address, [tool.command, *tool.args], tool.env, ROOT, timeout + 10
                )
            )
            mount = f"/run/tool-{idx}.sock"
            args += ["--ro-bind", str(address), mount]
            wrapped[name] = StdioTool(
                "/usr/bin/python3", ("-I", "/opt/pipe.py", mount), {}
            )
        if wrapped:
            args += ["--ro-bind", str(ROOT / "tools/team_pipe.py"), "/opt/pipe.py"]
        if agent.model_origin:
            url = urlsplit(agent.model_origin)
            host = url.hostname
            if not host:
                raise ValueError("Missing model host")
            port = url.port or 443
            local = url.scheme == "http"

            class Origin(socketserver.StreamRequestHandler):
                @override
                def handle(self) -> None:
                    targets = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                    ips = [ipaddress.ip_address(str(row[4][0])) for row in targets]
                    if not ips or any(
                        (
                            not ip.is_loopback
                            if local
                            else not ip.is_global or ip.is_multicast
                        )
                        for ip in ips
                    ):
                        return
                    with (
                        socket.create_connection(
                            (str(ips[0]), port), timeout=8
                        ) as upstream,
                        selectors.DefaultSelector() as sel,
                    ):
                        client = cast(socket.socket, self.connection)
                        _ = sel.register(client, selectors.EVENT_READ, upstream)
                        _ = sel.register(upstream, selectors.EVENT_READ, client)
                        while events := sel.select(timeout=timeout):
                            for key, _mask in events:
                                body = cast(socket.socket, key.fileobj).recv(65536)
                                if not body:
                                    return
                                cast(socket.socket, key.data).sendall(body)

            sock = sockets / "model"
            relay = socketserver.ThreadingUnixStreamServer(str(sock), Origin)
            relay.daemon_threads = True
            _ = stack.enter_context(serve_local(relay))
            args += [
                "--ro-bind",
                str(sock),
                "/run/origin.sock",
                "--ro-bind",
                str(ROOT / "tools/browser/inside.py"),
                "/opt/transport.py",
            ]
            if not local:
                for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                    args += ["--setenv", var, "http://127.0.0.1:8787"]
                args += ["--setenv", "NODE_USE_ENV_PROXY", "1"]
            runner = [
                "/usr/bin/python3",
                "-I",
                "/opt/transport.py",
                f"local:{port}" if local else f"{host}:{port}",
                *runner,
            ]

        protected = [
            vault_directory().resolve(),
            state_dir() / "profiles",
            ROOT / "secrets",
            ROOT / "data/local/socket",
            ROOT / "backups",
        ]
        protected.extend(
            Path(os.environ[key]).resolve()
            for key in (
                "AIOS_CONTROL_CONFIG",
                "AIOS_ACCESS_FILE",
                "AIOS_BOT_TOKEN_FILE",
                "AIOS_TEAM_POLICY",
            )
            if key in os.environ
        )
        for index, flag in enumerate(args):
            if flag in ("--bind", "--ro-bind"):
                mount = Path(args[index + 1]).resolve()
                if any(
                    item.is_relative_to(mount) or mount.is_relative_to(item)
                    for item in protected
                ):
                    raise ValueError(
                        "Worker mount overlaps the controller credential vault"
                    )

        def wrap(command: list[str]) -> list[str]:
            if command[0] != agent.engine:
                raise ValueError("Unexpected native engine")
            return [
                *args,
                "--",
                *runner,
                *[
                    "/opt/gemini-policy.toml" if v == str(policy) else v
                    for v in command[1:]
                ],
            ]

        yield wrap, wrapped
