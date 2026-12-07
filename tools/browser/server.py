"""A project-scoped MCP server backed by the installed Microsoft Playwright MCP."""

import argparse
import asyncio
import ipaddress
import json
import os
import re
import shutil
import socket
import sys
import tempfile
from collections.abc import Callable
from contextlib import AsyncExitStack, ExitStack
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server
from mcp.types import CallToolResult, Tool

from core.documents import Document
from core.emergency import check_running, epoch
from core.locks import locked
from core.project_permissions import (
    LOCAL_SITE,
    BrowserSites,
    Permissions,
    allows_navigation,
    session_permissions,
)
from core.resources import default_resource_root, use_resource
from core.team_policy import digest
from core.tool_receipts import record
from tools.linux_runtime import isolated_command
from tools.orchestrator_mcp.server import serve

from .inside import PROXY_URL, copy, origin_socket

ALLOWED = frozenset(
    {
        "browser_navigate",
        "browser_snapshot",
        "browser_click",
        "browser_type",
        "browser_fill_form",
        "browser_press_key",
        "browser_take_screenshot",
        "browser_select_option",
        "browser_wait_for",
        "browser_close",
    }
)
FIXTURE = LOCAL_SITE


class Arguments(argparse.Namespace):
    project: str = ""
    permission_project: str | None = None
    root: Path = Path()
    site: Path | None = None
    origin: str | None = None
    chrome: Path = Path()
    display: int | None = None
    authority: Path | None = None
    persistent: bool = False
    client: str | None = None
    resource_root: Path = Path()
    scheduler_run: str | None = None
    audit_file: Path | None = None


async def gateway(
    client: ClientSession,
    origins: tuple[str, ...],
    validate_owner: Callable[[], None],
    audit: Path | None = None,
) -> None:
    started_epoch = epoch()
    registry = {
        t.name: t for t in (await client.list_tools()).tools if t.name in ALLOWED
    }
    if registry.keys() != ALLOWED:
        raise ValueError(
            "Installed Playwright MCP tool list differs from the verified version"
        )
    server: Server[object, object] = Server("aios-browser")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return list(registry.values())

    @server.call_tool()
    async def call_tool(name: str, arguments: Document) -> CallToolResult:
        check_running()
        if started_epoch != epoch():
            raise ValueError("Browser session predates emergency stop")
        validate_owner()
        if name not in registry:
            raise ValueError("Browser operation outside the allowed set")
        if name == "browser_navigate":
            url = arguments.get("url")
            if not isinstance(url, str) or not allows_navigation(url, origins):
                if isinstance(url, str):
                    record(audit, "browser_navigate_denied", url.encode())
                raise ValueError("Navigation outside the configured origin")
        filename = arguments.get("filename")
        if filename is not None and (
            not isinstance(filename, str)
            or not re.fullmatch(r"[\w-]{1,90}\.(png|jpg|md)", filename)
        ):
            raise ValueError("Use a simple artifact filename")
        result = await client.call_tool(name, dict(arguments))
        if not result.isError:
            record(audit, name, result.model_dump_json().encode())
        return result

    await serve(server)


async def upstream(
    host: str, port: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Resolve per connection and connect to the validated numeric address."""
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
        values = [ipaddress.ip_address(str(row[4][0])) for row in addresses]
        if not values or any(
            not value.is_global or value.is_multicast for value in values
        ):
            return
        peer, output = await asyncio.wait_for(
            asyncio.open_connection(str(values[0]), port), 8
        )
        try:
            _ = await asyncio.gather(copy(reader, output), copy(peer, writer))
        finally:
            output.close()
    except (OSError, ValueError, asyncio.TimeoutError):
        pass
    finally:
        writer.close()


def effective_sites(args: Arguments, permissions: Permissions) -> BrowserSites:
    sites = permissions.browsers.get("browser:" + args.project)
    if sites is None:
        return BrowserSites(
            local=args.site is not None, origins=(args.origin,) if args.origin else ()
        )
    return BrowserSites(
        local=sites.local and args.site is not None, origins=sites.origins
    )


async def run(args: Arguments) -> None:
    if (
        not re.fullmatch("[a-zA-Z0-9_-]{1,80}", args.project)
        or not args.root.is_absolute()
    ):
        raise ValueError("Invalid browser root or project identifier")
    node, executable = shutil.which("node"), shutil.which("playwright-mcp")
    if node is None or executable is None:
        raise ValueError(
            "Install the pinned Playwright MCP and Node in the controller PATH"
        )
    package = Path(executable).resolve().parent
    if json.loads((package / "package.json").read_bytes())["version"] != "0.0.86":
        raise ValueError("Playwright MCP 0.0.86 required")
    chrome = args.chrome.resolve(strict=True)
    if chrome.name != "chrome" or not os.access(chrome, os.X_OK):
        raise ValueError("Specify the installed Chromium chrome executable")
    folder = args.root / args.project
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    if (
        folder.resolve() != folder
        or folder.stat().st_uid != os.getuid()
        or folder.stat().st_mode & 0o077
    ):
        raise ValueError("Expected a private controller-owned project directory")
    with ExitStack() as files:
        validate_owner = files.enter_context(
            use_resource(
                args.resource_root, "browser:" + args.project, args.scheduler_run
            )
        )
        permissions = files.enter_context(
            session_permissions(args.resource_root, args.permission_project)
        )
        sites = effective_sites(args, permissions)
        if not sites.allowed:
            raise ValueError("Browser access is disabled for this project")
        if args.persistent:
            _ = files.enter_context(locked(folder / "profile.lock", wait=False))
        session = Path(files.enter_context(tempfile.TemporaryDirectory(dir=folder)))
        home = session / "home"
        home.mkdir(mode=0o700)
        artifacts = Path(tempfile.mkdtemp(prefix="artifacts-", dir=folder))
        command = isolated_command(
            home, display=args.display, authority=args.authority, cwd="/work"
        )
        command += [
            "--ro-bind",
            str(Path(node).resolve()),
            "/opt/node",
            "--ro-bind",
            str(package),
            "/opt/mcp",
            "--ro-bind",
            str(chrome.parent),
            "/opt/chrome",
            "--ro-bind",
            str(Path(__file__).with_name("inside.py").resolve()),
            "/opt/inside.py",
            "--bind",
            str(artifacts),
            "/work",
        ]
        options = [
            "--executable-path",
            "/opt/chrome/chrome",
            "--sandbox",
            "--block-service-workers",
            "--ignore-roots",
            "--no-webmcp",
            "--output-dir",
            "/work",
            "--output-max-size",
            "16777216",
            "--timeout-navigation",
            "7000",
        ]
        if args.display is None:
            options += ["--headless"]
        if args.persistent:
            scope = digest([args.permission_project, sorted(sites.allowed)])
            profile = folder / (
                "profile-" + scope if args.permission_project else "profile"
            )
            profile.mkdir(mode=0o700, exist_ok=True)
            command += ["--bind", str(profile), "/profile"]
            options += ["--user-data-dir", "/profile"]
        else:
            options += ["--isolated"]
        async with AsyncExitStack() as services:
            routes: list[str] = []
            if sites.local and args.site is not None:
                routes.append("fixture")
                site = args.site.resolve(strict=True)
                if not site.is_dir() or any(
                    p.is_symlink() or not (p.is_file() or p.is_dir())
                    for p in site.rglob("*")
                ):
                    raise ValueError(
                        "Test site must contain only regular files and directories"
                    )
                command += ["--ro-bind", str(site), "/site"]
            for index, origin in enumerate(sites.origins):
                url = urlsplit(origin)
                assert url.hostname is not None
                host, port = url.hostname, url.port or 443
                routes.append(f"{host}:{port}")
                sock = session / f"origin-{index}.sock"
                relay = await asyncio.start_unix_server(
                    partial(upstream, host, port), path=sock
                )
                _ = await services.enter_async_context(relay)
                command += ["--ro-bind", str(sock), origin_socket(index)]
            if sites.origins:
                options += [
                    "--proxy-server",
                    PROXY_URL,
                    "--proxy-bypass",
                    "<-loopback>;127.0.0.1:8787" if sites.local else "<-loopback>",
                ]
            command += [
                "--",
                "/usr/bin/python3",
                "-I",
                "/opt/inside.py",
                "sites",
                *routes,
                "--",
                "/opt/node",
                "/opt/mcp/cli.js",
                "--allowed-origins",
                ";".join(sites.allowed),
                *options,
            ]
            params = StdioServerParameters(command=command[0], args=command[1:])
            streams = await services.enter_async_context(stdio_client(params))
            client = await services.enter_async_context(ClientSession(*streams))
            _ = await client.initialize()
            await gateway(client, sites.allowed, validate_owner, args.audit_file)


def browser_arguments(argv: list[str] | None = None) -> Arguments:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--project", required=True)
    _ = parser.add_argument("--permission-project")
    _ = parser.add_argument("--root", type=Path, required=True)
    _ = parser.add_argument("--chrome", type=Path, required=True)
    location = parser.add_mutually_exclusive_group(required=True)
    _ = location.add_argument("--site", type=Path)
    _ = location.add_argument("--origin")
    _ = parser.add_argument("--persistent", action="store_true")
    _ = parser.add_argument("--display", type=int)
    _ = parser.add_argument("--authority", type=Path)
    _ = parser.add_argument("--audit-file", type=Path)
    _ = parser.add_argument("--scheduler-run")
    _ = parser.add_argument(
        "--resource-root", type=Path, default=default_resource_root()
    )
    _ = parser.add_argument(
        "--client",
        choices=["codex", "claude"],
        help="Print this worker's stdio MCP configuration",
    )
    args = parser.parse_args(argv, namespace=Arguments())
    if (args.display is None) != (args.authority is None):
        parser.error("Provide both --display and --authority")
    return args


def main() -> None:
    args = browser_arguments()
    if args.client is not None:
        params = [
            "--project",
            args.project,
            "--root",
            str(args.root.resolve()),
            "--chrome",
            str(args.chrome.resolve()),
        ]
        params += ["--resource-root", str(args.resource_root.resolve())]
        if args.permission_project:
            params += ["--permission-project", args.permission_project]
        if args.scheduler_run:
            params += ["--scheduler-run", args.scheduler_run]
        if args.site is not None:
            params += ["--site", str(args.site.resolve())]
        elif args.origin:
            params += ["--origin", args.origin]
        if args.persistent:
            params.append("--persistent")
        if args.display is not None and args.authority is not None:
            params += [
                "--display",
                str(args.display),
                "--authority",
                str(args.authority.resolve()),
            ]

        executable = sys.executable
        # Running by module needs the trusted checkout, independent of a worker's task cwd.
        argv = ["-B", "-m", "tools.browser.server", *params]
        root = str(Path(__file__).resolve().parents[2])
        env = {"PYTHONPATH": root, "PATH": os.environ["PATH"]}
        if args.client == "codex":
            print(
                "[mcp_servers.aios-browser]\ncommand = "
                + json.dumps(executable)
                + "\nargs = "
                + json.dumps(argv)
                + "\n[mcp_servers.aios-browser.env]\nPYTHONPATH = "
                + json.dumps(root)
                + "\nPATH = "
                + json.dumps(env["PATH"])
            )
        else:
            print(
                json.dumps(
                    {
                        "mcpServers": {
                            "aios-browser": {
                                "command": executable,
                                "args": argv,
                                "env": env,
                            }
                        }
                    }
                )
            )
        return
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
