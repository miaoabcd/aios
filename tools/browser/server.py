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
from datetime import timedelta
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
    MAX_BROWSER_ORIGINS,
    BrowserSites,
    Permissions,
    allows_navigation,
    browser_scope,
    https_origin,
    session_permissions,
)
from core.resources import default_resource_root, use_resource
from core.team_policy import digest
from core.tool_receipts import record
from tools.linux_runtime import isolated_command, socket_directory
from tools.orchestrator_mcp.stdio import serve

from .inside import PROXY_URL, PUBLIC_SOCKET, origin_socket, relay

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
    permission_root: Path | None = None
    root: Path = Path()
    site: Path | None = None
    origin: str | None = None
    chrome: Path = Path()
    display: int | None = None
    authority: Path | None = None
    persistent: bool = False
    research_only: bool = False
    client: str | None = None
    resource_root: Path = Path()
    scheduler_run: str | None = None
    audit_file: Path | None = None
    output_dir: Path | None = None


async def gateway(
    client: ClientSession,
    origins: tuple[str, ...],
    validate_owner: Callable[[], None],
    audit: Path | None = None,
    *,
    request_scope: str | None = None,
    public_web: bool = False,
    research_only: bool = False,
) -> None:
    started_epoch = epoch()
    registry = {
        t.name: t for t in (await client.list_tools()).tools if t.name in ALLOWED
    }
    if registry.keys() != ALLOWED:
        raise ValueError(
            "Installed Playwright MCP tool list differs from the verified version"
        )
    if research_only:
        registry = {k: v for k, v in registry.items() if k in {
            "browser_navigate", "browser_snapshot", "browser_take_screenshot", "browser_wait_for", "browser_close"
        }}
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
            if not isinstance(url, str) or not await permitted_navigation(url, origins, public_web):
                if isinstance(url, str):
                    record(audit, "browser_navigate_denied", url.encode())
                if request_scope and audit is not None and isinstance(url, str):
                    origin = await requestable_origin(url)
                    if origin is not None:
                        with audit.open("a", encoding="utf-8") as stream:
                            _ = stream.write(
                                json.dumps(
                                    {
                                        "operation": "browser_site_requested",
                                        "origin": origin,
                                        "browser_scope": request_scope,
                                        "at_capacity": len(origins) - int(LOCAL_SITE in origins) >= MAX_BROWSER_ORIGINS,
                                    }
                                )
                                + "\n"
                            )
                        raise ValueError(
                            "Website approval required for "
                            + origin
                            + ". End this turn so the controller can request approval."
                        )
                raise ValueError("Navigation outside the configured origin")
        filename = arguments.get("filename")
        if filename is not None and (
            not isinstance(filename, str)
            or not re.fullmatch(r"[\w-]{1,90}\.(png|jpg|md)", filename)
        ):
            raise ValueError("Use a simple artifact filename")
        timeout = timedelta(seconds=45) if public_web and name in {"browser_navigate", "browser_snapshot"} else None
        result = await client.call_tool(name, dict(arguments), read_timeout_seconds=timeout)
        if not result.isError:
            record(audit, name, result.model_dump_json().encode())
            if research_only and name == "browser_navigate":
                record(audit, "research_url", str(arguments["url"]).encode())
        return result

    await serve(server)


async def public_addresses(
    host: str, port: int
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    addresses = await asyncio.wait_for(
        asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), 8
    )
    values = [ipaddress.ip_address(str(row[4][0])) for row in addresses]
    if any(
        not ip.is_global or ip.is_multicast or ip.is_reserved or (
            isinstance(ip, ipaddress.IPv6Address)
            and (ip.is_site_local or ip.sixtofour is not None or ip.teredo is not None or ip.ipv4_mapped is not None)
        ) for ip in values
    ):
        return []
    return values


async def requestable_origin(url: str) -> str | None:
    try:
        if "\\" in url or any(ord(c) < 32 for c in url):
            return None
        parsed = urlsplit(url)
        origin = https_origin(f"{parsed.scheme}://{parsed.netloc}")
        if parsed.hostname and await public_addresses(
            parsed.hostname, parsed.port or 443
        ):
            return origin
    except (ValueError, OSError, asyncio.TimeoutError):
        pass
    return None


async def permitted_navigation(url: str, origins: tuple[str, ...], public_web: bool) -> bool:
    if allows_navigation(url, origins):
        return True
    origin = await requestable_origin(url) if public_web else None
    return origin is not None


async def upstream(
    host: str, port: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, connect: bool = False
) -> None:
    """Resolve per connection and connect to the validated numeric address."""
    try:
        values = await public_addresses(host, port)
        greeting = b""
        if connect:
            if not values:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            # This socket is for Chromium HTTPS requests. Wait for its TLS ClientHello
            # before opening a connection to the resolved, public destination.
            greeting = await asyncio.wait_for(reader.readexactly(6), 8)
            if greeting[:2] != b"\x16\x03" or greeting[5] != 1:
                return
        for address in dict.fromkeys(values):
            try:
                peer, output = await asyncio.wait_for(
                    asyncio.open_connection(str(address), port), 8
                )
                break
            except (OSError, asyncio.TimeoutError):
                continue
        else:
            return
        try:
            if greeting:
                output.write(greeting)
                await output.drain()
            await relay(reader, writer, peer, output)
        finally:
            output.close()
    except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


async def public_tunnel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Only Chromium's HTTPS CONNECT may cross this project-private socket."""
    try:
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 8)
        method, target, version = header.split(b"\r\n", 1)[0].split()
        if method != b"CONNECT" or version not in (b"HTTP/1.0", b"HTTP/1.1"):
            raise ValueError("HTTPS required")
        origin = https_origin("https://" + target.decode("ascii"))
        parsed = urlsplit(origin)
        if parsed.hostname is None:
            raise ValueError("Missing hostname")
        await upstream(parsed.hostname, parsed.port or 443, reader, writer, connect=True)
    except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
    finally:
        writer.close()


def effective_sites(args: Arguments, permissions: Permissions) -> BrowserSites:
    sites = permissions.browsers.get("browser:" + args.project)
    if sites is None:
        return BrowserSites(
            local=args.site is not None, origins=(args.origin,) if args.origin else ()
        )
    return BrowserSites(
        local=sites.local and args.site is not None, origins=sites.origins, public_web=sites.public_web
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
            session_permissions(args.permission_root or args.resource_root, args.permission_project)
        )
        sites = effective_sites(args, permissions)
        request_scope = (
            browser_scope(args.permission_project, "browser:" + args.project, args.root)
            if args.scheduler_run and args.permission_project and args.audit_file
            else None
        )
        if not sites.allowed and not sites.public_web and not request_scope:
            raise ValueError("Browser access is disabled for this project")
        if args.persistent:
            _ = files.enter_context(locked(folder / "profile.lock", wait=False))
        session = Path(files.enter_context(tempfile.TemporaryDirectory(dir=folder)))
        home = session / "home"
        home.mkdir(mode=0o700)
        artifacts = args.output_dir or Path(tempfile.mkdtemp(prefix="artifacts-", dir=folder))
        if (artifacts.resolve(strict=True) != artifacts or not artifacts.is_dir()
                or artifacts.stat().st_uid != os.getuid() or artifacts.stat().st_mode & 0o077):
            raise ValueError("Expected a private task output directory")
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
            scope = digest([args.permission_project, sorted(sites.allowed), "public"]) if sites.public_web else digest([args.permission_project, sorted(sites.allowed)])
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
            socket_dir = files.enter_context(socket_directory(session))
            if sites.public_web:
                routes.append("public")
                config = Path(__file__).with_name("public-browser.json").resolve(strict=True)
                command += ["--ro-bind", str(config), "/opt/public-browser.json"]
                options += ["--config", "/opt/public-browser.json"]
                sock = session / "public-browser.sock"
                relay = await asyncio.start_unix_server(public_tunnel, path=socket_dir / sock.name, limit=16384)
                _ = await services.enter_async_context(relay)
                command += ["--ro-bind", str(sock), PUBLIC_SOCKET]
            for index, origin in enumerate(() if sites.public_web else sites.origins):
                url = urlsplit(origin)
                assert url.hostname is not None
                host, port = url.hostname, url.port or 443
                routes.append(f"{host}:{port}")
                sock = session / f"origin-{index}.sock"
                relay = await asyncio.start_unix_server(
                    partial(upstream, host, port), path=socket_dir / sock.name
                )
                _ = await services.enter_async_context(relay)
                command += ["--ro-bind", str(sock), origin_socket(index)]
            if sites.origins or sites.public_web:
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
                *([] if sites.public_web else ["--allowed-origins", ";".join(sites.allowed)]),
                *options,
            ]
            params = StdioServerParameters(command=command[0], args=command[1:])
            streams = await services.enter_async_context(stdio_client(params))
            client = await services.enter_async_context(ClientSession(*streams))
            _ = await client.initialize()
            if request_scope or sites.public_web or args.research_only:
                await gateway(
                    client,
                    sites.allowed,
                    validate_owner,
                    args.audit_file,
                    request_scope=None if args.research_only else request_scope,
                    public_web=sites.public_web,
                    research_only=args.research_only,
                )
            else:
                await gateway(client, sites.allowed, validate_owner, args.audit_file)


def browser_arguments(argv: list[str] | None = None) -> Arguments:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--project", required=True)
    _ = parser.add_argument("--permission-project")
    _ = parser.add_argument("--permission-root", type=Path)
    _ = parser.add_argument("--root", type=Path, required=True)
    _ = parser.add_argument("--chrome", type=Path, required=True)
    location = parser.add_mutually_exclusive_group(required=True)
    _ = location.add_argument("--site", type=Path)
    _ = location.add_argument("--origin")
    _ = parser.add_argument("--persistent", action="store_true")
    _ = parser.add_argument("--research-only", action="store_true")
    _ = parser.add_argument("--display", type=int)
    _ = parser.add_argument("--authority", type=Path)
    _ = parser.add_argument("--audit-file", type=Path)
    _ = parser.add_argument("--output-dir", type=Path)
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
        if args.output_dir:
            params += ["--output-dir", str(args.output_dir)]
        if args.permission_root:
            params += ["--permission-root", str(args.permission_root)]
        if args.permission_project:
            params += ["--permission-project", args.permission_project]
        if args.scheduler_run:
            params += ["--scheduler-run", args.scheduler_run]
        if args.research_only:
            params.append("--research-only")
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
