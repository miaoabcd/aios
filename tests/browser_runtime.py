"""Exercise both worker configurations against a real browser on a private local site."""

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

from core.documents import (
    Document,
    document,
    is_string_list,
    load_document,
    string_field,
)
from core.project_permissions import (
    BrowserSites,
    PermissionEdit,
    Permissions,
    project_permissions,
)
from tests.gui import chrome_executable, private_desktop
from tests.workspace import WorkspaceTest
from tools.browser import server
from tools.browser.server import ALLOWED, FIXTURE


class BrowserRuntimeTest(WorkspaceTest):
    def test_research_browser_exposes_only_reading_tools_and_records_navigations(self):
        site = self.root / "articles"
        site.mkdir()
        _ = (site / "index.html").write_text("<title>Evidence</title><p>Observed event</p>")
        audit = self.root / "evidence.jsonl"
        params = StdioServerParameters(command=sys.executable, args=[
            "-B", "-m", "tools.browser.server", "--project", "read", "--site", str(site),
            "--chrome", str(chrome_executable()), "--root", str(self.root / "profiles"),
            "--resource-root", str(self.root / "locks"), "--research-only", "--audit-file", str(audit),
        ])

        async def check():
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                _ = await client.initialize()
                self.assertEqual({t.name for t in (await client.list_tools()).tools}, {
                    "browser_navigate", "browser_snapshot", "browser_take_screenshot", "browser_wait_for", "browser_close"})
                result = await client.call_tool("browser_navigate", {"url": FIXTURE + "/"})
                self.assertFalse(result.isError)
                self.assertTrue((await client.call_tool("browser_click", {"ref": "invalid"})).isError)
        asyncio.run(check())
        records = [load_document(line) for line in audit.read_text().splitlines()]
        self.assertIn({"operation": "research_url", "sha256": hashlib.sha256((FIXTURE + "/").encode()).hexdigest()}, records)

    def test_public_browser_proxy_allows_https_and_keeps_private_destinations_closed(self):
        async def check():
            path = self.root / "public.sock"
            relay = await asyncio.start_unix_server(server.public_tunnel, path)
            async with relay:
                for target in ("localhost:443", "127.0.0.1:443", "example.org:65536", "name@public.example:443"):
                    reader, writer = await asyncio.open_unix_connection(path)
                    writer.write(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
                    self.assertIn(b"403 Forbidden", await reader.read())
                    writer.close()
                    await writer.wait_closed()
                with patch.object(server, "upstream", autospec=True) as upstream:
                    reader, writer = await asyncio.open_unix_connection(path)
                    writer.write(b"CONNECT public.example:8443 HTTP/1.1\r\n\r\n")
                    _ = await reader.read()
                    writer.close()
                    await writer.wait_closed()
                    _ = upstream.assert_awaited_once()
                    self.assertEqual(upstream.await_args.args[:2] if upstream.await_args else (), ("public.example", 8443))
                with (
                    patch.object(server, "public_addresses", autospec=True, return_value=[ipaddress.ip_address("93.184.216.34")]),
                    patch.object(asyncio, "open_connection", autospec=True) as connect,
                ):
                    reader, writer = await asyncio.open_unix_connection(path)
                    writer.write(b"CONNECT public.example:8443 HTTP/1.1\r\n\r\n")
                    self.assertIn(b"200 Connection Established", await reader.readuntil(b"\r\n\r\n"))
                    writer.write(b"plain!")
                    self.assertEqual(await reader.read(), b"")
                    writer.close()
                    await writer.wait_closed()
                    _ = connect.assert_not_awaited()
            self.assertEqual(await server.public_addresses("localhost", 443), [])
        asyncio.run(check())

    def test_browser_routes_only_configured_https_dependencies(self):
        site = self.root / "site"
        site.mkdir()
        hosts = ("first.example", "second.example:8443", "unlisted.example")
        _ = (site / "index.html").write_text(
            "<title>Resource test</title>"
            + "".join(f'<img src="https://{host}/icon">' for host in hosts)
        )
        args = server.browser_arguments(
            [
                "--project",
                "desk",
                "--permission-project",
                "research",
                "--resource-root",
                str(self.root / "locks"),
                "--site",
                str(site),
                "--chrome",
                str(chrome_executable()),
                "--root",
                str(self.root / ("project-" + "a" * 100) / "browsers"),
            ]
        )
        defaults = Permissions(
            browsers={"browser:desk": BrowserSites(local=True, origins=())}, desktops={}
        )
        initial = project_permissions(args.resource_root, "research", defaults, None)
        sites = BrowserSites(
            local=True, origins=tuple("https://" + host for host in hosts[:2])
        )
        settings = Permissions(browsers={"browser:desk": sites}, desktops={})
        _ = project_permissions(
            args.resource_root,
            "research",
            defaults,
            PermissionEdit(revision=initial.revision, permissions=settings),
        )
        seen: set[str] = set()

        async def capture(
            host: str,
            port: int,
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ):
            try:
                if await asyncio.wait_for(reader.read(1), 5) == b"\x16":
                    seen.add(f"{host}:{port}")
            finally:
                writer.close()

        async def navigate(
            client: ClientSession,
            origins: tuple[str, ...],
            owner: Callable[[], None],
            _audit: Path | None,
        ):
            self.assertEqual(origins, sites.allowed)
            owner()
            result = await client.call_tool("browser_navigate", {"url": FIXTURE + "/"})
            self.assertFalse(result.isError, result.content)
            for _ in range(50):
                if len(seen) == 2:
                    break
                await asyncio.sleep(0.1)
            self.assertEqual(seen, {"first.example:443", "second.example:8443"})

        with (
            patch.object(server, "upstream", capture),
            patch.object(server, "gateway", navigate),
        ):
            asyncio.run(server.run(args))
        disabled = Permissions(
            browsers={"browser:desk": BrowserSites(local=False, origins=())},
            desktops={},
        )
        saved = project_permissions(args.resource_root, "research", defaults, None)
        _ = project_permissions(
            args.resource_root,
            "research",
            defaults,
            PermissionEdit(revision=saved.revision, permissions=disabled),
        )
        with self.assertRaisesRegex(ValueError, "disabled"):
            asyncio.run(server.run(args))

    def test_both_worker_clients_and_profile_isolation(self):
        site = self.root / "site"
        site.mkdir()
        _ = (
            site / "index.html"
        ).write_text("""<!doctype html><title>Project fixture</title>
            <label>Name <input></label><button onclick="localStorage.name=document.querySelector('input').value;
            document.querySelector('output').textContent=localStorage.name">Save</button>
            <output></output><a href="fixture.txt" download>Download fixture</a>
            <script>document.querySelector('output').textContent=localStorage.name||'New project'</script>""")
        _ = (site / "fixture.txt").write_text("verified fixture\n")
        client_home = self.root / "cli-home"
        client_home.mkdir(mode=0o700)
        client_env = {
            "HOME": str(client_home),
            "PATH": os.environ["PATH"],
            "CODEX_HOME": str(client_home),
            "CLAUDE_CONFIG_DIR": str(client_home / "claude"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        chrome = chrome_executable()
        output = self.root / "profiles"
        delivery = self.root / "task-output"
        delivery.mkdir(mode=0o700)

        async def visit(
            worker: str, project: str, persistent: bool, *, editing: bool = False
        ):
            flags = [
                "--project",
                project,
                "--root",
                str(output),
                "--site",
                str(site),
                "--chrome",
                str(chrome),
            ]
            flags += ["--resource-root", str(self.root / "resource-locks")]
            if editing:
                flags += [
                    "--output-dir",
                    str(delivery),
                    "--display",
                    str(desktop.policy.display),
                    "--authority",
                    desktop.env["XAUTHORITY"],
                ]
            if persistent:
                flags.append("--persistent")
            cmd = [sys.executable, "-B", "-m", "tools.browser.server", *flags]
            cfg = await asyncio.to_thread(
                subprocess.check_output, [*cmd, "--client", worker], text=True
            )
            if worker == "claude":
                binding = document(
                    document(load_document(cfg)["mcpServers"])["aios-browser"]
                )
                if project == "alpha":
                    _ = await asyncio.to_thread(
                        subprocess.run,
                        [
                            "claude",
                            "mcp",
                            "add-json",
                            "--scope",
                            "user",
                            "aios-browser",
                            json.dumps(binding),
                        ],
                        env=client_env,
                        cwd=client_home,
                        check=True,
                        capture_output=True,
                        timeout=15,
                    )
                    found = await asyncio.to_thread(
                        subprocess.check_output,
                        ["claude", "mcp", "get", "aios-browser"],
                        env=client_env,
                        cwd=client_home,
                        text=True,
                        timeout=35,
                    )
                    self.assertIn("Connected", found)

            else:
                _ = (client_home / "config.toml").write_text(cfg)
                found = await asyncio.to_thread(
                    subprocess.check_output,
                    ["codex", "mcp", "get", "--json", "aios-browser"],
                    env=client_env,
                    cwd=client_home,
                    text=True,
                    timeout=15,
                )
                binding = document(load_document(found)["transport"])
            argv = binding["args"]
            if not is_string_list(argv):
                self.fail("Missing stdio launch arguments")
            environment = document(binding["env"])
            params = StdioServerParameters(
                command=string_field(binding, "command"),
                args=[*argv, "--audit-file", str(client_home / "observations.jsonl")],
                env={
                    key: string_field(environment, key)
                    for key in ("PATH", "PYTHONPATH")
                },
            )
            async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
                _ = await client.initialize()
                self.assertEqual(
                    {tool.name for tool in (await client.list_tools()).tools}, ALLOWED
                )

                async def call(name: str, args: Document) -> str:
                    reply = await client.call_tool(name, args)
                    self.assertFalse(reply.isError, reply.content)
                    return "\n".join(
                        block.text
                        for block in reply.content
                        if isinstance(block, TextContent)
                    )

                _ = await call("browser_navigate", {"url": FIXTURE + "/"})
                page = await call("browser_snapshot", {})
                if editing:
                    self.assertIn(
                        "chrom", desktop.command("wmctrl", "-lx").decode().lower()
                    )
                self.assertTrue(
                    (
                        await client.call_tool(
                            "browser_navigate", {"url": "http://169.254.169.254/"}
                        )
                    ).isError
                )
                audit = client_home / "observations.jsonl"
                self.assertIn(
                    {
                        "operation": "browser_navigate_denied",
                        "sha256": hashlib.sha256(b"http://169.254.169.254/").hexdigest(),
                    },
                    [load_document(line) for line in audit.read_bytes().splitlines()],
                )
                if not editing:
                    return page

                def ref(snapshot: str, label: str) -> str:
                    line = next(
                        line
                        for line in snapshot.splitlines()
                        if label in line and "ref=" in line
                    )
                    match = re.search(r"ref=(e\d+)", line)
                    if match is None:
                        self.fail(line)
                    return match[1]

                _ = await call(
                    "browser_type",
                    {
                        "target": ref(page, 'textbox "Name"'),
                        "text": "Verified browser run",
                    },
                )
                page = await call("browser_snapshot", {})
                _ = await call("browser_click", {"target": ref(page, 'button "Save"')})
                page = await call("browser_snapshot", {})
                self.assertIn("Verified browser run", page)
                _ = await call(
                    "browser_click", {"target": ref(page, 'link "Download fixture"')}
                )
                _ = await call(
                    "browser_take_screenshot",
                    {"filename": "proof.png", "type": "png", "scale": "css"},
                )
                self.assertTrue(
                    any(
                        p.read_bytes() == b"verified fixture\n"
                        for p in delivery.iterdir()
                        if p.is_file() and p.suffix == ".txt"
                    )
                )
                proof = delivery / "proof.png"
                self.assertTrue(proof.read_bytes().startswith(b"\x89PNG"))
                evidence = os.environ.get("AIOS_BROWSER_EVIDENCE")
                if evidence:
                    folder = Path(evidence)
                    folder.mkdir(parents=True, exist_ok=True)
                    _ = (folder / "page.png").write_bytes(proof.read_bytes())
                _ = await call("browser_navigate", {"url": FIXTURE + "/network.html"})
                _ = await call("browser_wait_for", {"text": "Host blocked"})
                return page

        async def exercise():
            hits: list[bool] = []

            def unexpected(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
                hits.append(True)
                writer.close()

            async with await asyncio.start_server(
                unexpected, "127.0.0.1", 0
            ) as listener:
                port = cast(tuple[str, int], listener.sockets[0].getsockname())[1]
                _ = (site / "network.html").write_text(f"""<body><script>
                     fetch('http://127.0.0.1:{port}/private', {{mode:'no-cors'}})
                     .then(() => document.body.textContent='Host reached')
                     .catch(() => document.body.textContent='Host blocked')</script></body>""")
                _ = await visit("codex", "alpha", True, editing=True)
                self.assertEqual(hits, [])
            self.assertIn("Verified browser run", await visit("claude", "alpha", True))
            self.assertIn("New project", await visit("claude", "beta", True))
            self.assertIn("New project", await visit("codex", "alpha", False))

        with private_desktop(self.root) as desktop:
            asyncio.run(exercise())
