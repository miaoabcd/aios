"""Run explicitly on Linux with Xvfb, XFCE, noVNC and the documented GUI packages."""

import asyncio
import base64
import errno
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import zipfile
from contextlib import ExitStack
from http.client import HTTPResponse
from pathlib import Path
from typing import cast
from urllib.request import urlopen
from xml.etree import ElementTree

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ImageContent, TextContent

from core.controller_config import DesktopBinding
from core.documents import Document
from core.project_permissions import PermissionEdit, Permissions, project_permissions
from tests.gui import ADMIN, chrome_executable, private_desktop
from tests.workspace import WorkspaceTest
from tools.computer_use.desktop import TOOLS
from tools.computer_use.policy import Policy


class DesktopRuntimeTest(WorkspaceTest):
    def test_writer_document_and_application_scope(self):
        with private_desktop(self.root) as desktop:
            docs = Path(desktop.env["HOME"]) / "Desktop"
            docs.mkdir(exist_ok=True)
            _ = (docs / "review.txt").write_text("Original document")
            _ = subprocess.run(
                [
                    *desktop.sandbox(),
                    "--",
                    "libreoffice",
                    "-env:UserInstallation=file:///tmp/fixture",
                    "--headless",
                    "--convert-to",
                    "docx",
                    "--outdir",
                    "/home/desktop/Desktop",
                    "/home/desktop/Desktop/review.txt",
                ],
                check=True,
                capture_output=True,
                timeout=20,
            )
            grant = self.root / "writer.grant"
            grant.touch(mode=0o600)
            _ = grant.write_text(desktop.policy.grant(120, 250))
            binding = DesktopBinding(root=self.root, grant_file=grant)
            resource = f"desktop:{desktop.policy.display}"
            locks = self.root / "resources"
            baseline = Permissions(browsers={}, desktops={resource: ("editor",)})
            current = project_permissions(locks, "documents", baseline, None)
            edit_policy = PermissionEdit(
                revision=current.revision,
                permissions=Permissions(browsers={}, desktops={resource: ("writer",)}),
            )
            _ = project_permissions(locks, "documents", baseline, edit_policy)
            params = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-B",
                    "-m",
                    *binding.args(str(desktop.policy.display)),
                    "--permission-project",
                    "documents",
                    "--resource-root",
                    str(locks),
                ],
            )

            async def edit():
                async with (
                    stdio_client(params) as pipes,
                    ClientSession(*pipes) as client,
                ):
                    _ = await client.initialize()

                    async def call(name: str, arguments: Document) -> str:
                        result = await client.call_tool(name, dict(arguments))
                        self.assertFalse(result.isError, result.content)
                        return " ".join(
                            block.text
                            for block in result.content
                            if isinstance(block, TextContent)
                        )

                    async def focused(title: str) -> bool:
                        windows = (await call("list_windows", {})).splitlines()
                        matching = {
                            int(window.split()[0])
                            for window in windows
                            if title in window
                        }
                        active = re.search(
                            rb"0x[\da-fA-F]+",
                            desktop.command("xprop", "-root", "_NET_ACTIVE_WINDOW"),
                        )
                        return active is not None and int(active[0], 16) in matching

                    async def wait_window(title: str) -> None:
                        deadline = time.monotonic() + 8
                        while not await focused(title):
                            if time.monotonic() >= deadline:
                                self.fail(f"Expected Writer window {title}")
                            await asyncio.sleep(0.15)

                    self.assertTrue(
                        (
                            await client.call_tool(
                                "open_application", {"application": "editor"}
                            )
                        ).isError
                    )
                    _ = await call("open_application", {"application": "writer"})
                    self.assertFalse(
                        desktop.windows()
                    )  # A legacy editor-only binding cannot target Writer.
                    with self.assertRaises(ValueError):
                        _ = desktop.perform("type_text", {"text": "unpermitted"})
                    await asyncio.sleep(0.8)
                    if "Tip of the Day" in await call("list_windows", {}):
                        _ = await call("press_key", {"key": "Escape"})
                    _ = await call("press_key", {"key": "ctrl+o"})
                    await wait_window("Open")
                    _ = await call("press_key", {"key": "ctrl+l"})
                    _ = await call(
                        "type_text", {"text": "/home/desktop/Desktop/review.docx"}
                    )
                    _ = await call("press_key", {"key": "Return"})
                    await wait_window("review.docx")
                    _ = await call("press_key", {"key": "ctrl+a"})
                    _ = await call("type_text", {"text": "Worker 已验证 Writer"})
                    _ = await call("press_key", {"key": "ctrl+s"})
                    deadline = time.monotonic() + 8
                    confirmed = False
                    while True:
                        with zipfile.ZipFile(docs / "review.docx") as package:
                            document = ElementTree.fromstring(
                                package.read("word/document.xml")
                            )
                        if "Worker 已验证 Writer" in "".join(document.itertext()):
                            break
                        if not confirmed and await focused("Confirm File Format"):
                            _ = await call("press_key", {"key": "Return"})
                            confirmed = True
                        if time.monotonic() > deadline:
                            self.fail(
                                f"Writer did not persist the edit (format confirmed={confirmed})"
                            )
                        await asyncio.sleep(0.15)
                    _ = await call("open_application", {"application": "writer"})
                    await wait_window("review.docx")
                    _ = await call("press_key", {"key": "ctrl+q"})
                    desktop.policy.change_mode("idle")
                    self.assertTrue(
                        (
                            await client.call_tool(
                                "open_application", {"application": "writer"}
                            )
                        ).isError
                    )

            asyncio.run(edit())

    def test_real_editor_takeover(self):
        root = self.root
        evidence = Path(os.environ.get("AIOS_DESKTOP_EVIDENCE", str(root / "evidence")))
        evidence.mkdir(parents=True, exist_ok=True)
        with private_desktop(root) as desktop, ExitStack() as stack:
            policy = desktop.policy
            display = policy.display
            flags = ["--root", str(root), "--display", str(display)]
            # XFCE's abstract X11 socket belongs only to the private desktop network.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                self.assertEqual(
                    probe.connect_ex(f"\0/tmp/.X11-unix/X{display}"), errno.ECONNREFUSED
                )

            def launch(args: list[str]):
                log = stack.enter_context((root / f"{args[0]}.log").open("wb"))
                proc = stack.enter_context(
                    subprocess.Popen([*ADMIN, *args, *flags], stdout=log, stderr=log)
                )
                _ = stack.callback(proc.terminate)
                return proc

            grant = policy.grant(120, 40)
            grant_file = root / "worker.grant"
            grant_file.touch(mode=0o600)
            _ = grant_file.write_text(grant)
            other = Policy(root, display + 1)
            self.assertNotEqual(other.grant(60, 2), grant)
            params = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-B",
                    "-m",
                    "tools.computer_use.server",
                    *flags,
                    "--resource-root",
                    str(root / "resource-locks"),
                    "--grant-file",
                    str(grant_file),
                ],
            )

            async def check():
                async with (
                    stdio_client(params) as streams,
                    ClientSession(*streams) as client,
                ):
                    _ = await client.initialize()
                    self.assertEqual(
                        {tool.name for tool in (await client.list_tools()).tools},
                        set(TOOLS),
                    )
                    competing = await asyncio.to_thread(
                        subprocess.run,
                        [params.command, *params.args],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=8,
                        check=False,
                    )
                    self.assertNotEqual(competing.returncode, 0)
                    self.assertIn(b"Resource is already in use", competing.stderr)
                    self.assertFalse(
                        (
                            await client.call_tool(
                                "open_application", {"application": "editor"}
                            )
                        ).isError
                    )

                    async def snap(name: str):
                        result = await client.call_tool("screenshot", {})
                        content = result.content[0]
                        if not isinstance(content, ImageContent):
                            self.fail(str(content))
                        file = evidence / (name + ".png")
                        _ = file.write_bytes(
                            base64.b64decode(content.data, validate=True)
                        )
                        return file

                    _ = await snap("before")
                    self.assertTrue(
                        (await client.call_tool("click", {"x": 1700, "y": 500})).isError
                    )
                    click = await client.call_tool("click", {"x": 110, "y": 120})
                    self.assertFalse(click.isError, click.content)
                    test_text = "Computer Use Test"
                    answer = await client.call_tool(
                        "type_text", {"text": test_text + " 中文测试"}
                    )
                    self.assertFalse(answer.isError, answer.content)
                    await asyncio.sleep(0.3)
                    after = await snap("after")
                    ocr = (
                        await asyncio.to_thread(
                            subprocess.check_output,
                            [
                                "tesseract",
                                str(after),
                                "stdout",
                                "-l",
                                "eng+chi_sim",
                                "--psm",
                                "11",
                            ],
                            stderr=subprocess.DEVNULL,
                        )
                    ).decode()
                    self.assertIn(test_text.lower(), ocr.lower())
                    _ = (evidence / "ocr.txt").write_text(ocr)
                    # Check exact Unicode independently of the OCR engine's language heuristics.
                    _ = desktop.command("xdotool", "key", "ctrl+a", "ctrl+c")
                    self.assertEqual(
                        desktop.command(
                            "xclip", "-selection", "clipboard", "-out"
                        ).decode(),
                        test_text + " 中文测试",
                    )
                    password = root / "vncpasswd"
                    _ = await asyncio.to_thread(
                        subprocess.run,
                        ["x11vnc", "-storepasswd", "testonly", str(password)],
                        capture_output=True,
                        check=True,
                    )
                    ports: list[int] = []
                    with socket.socket() as one, socket.socket() as two:
                        for sock in (one, two):
                            sock.bind(("127.0.0.1", 0))
                            ports.append(cast(tuple[str, int], sock.getsockname())[1])
                    human = launch(
                        [
                            "takeover",
                            "--password-file",
                            str(password),
                            "--rfb-port",
                            str(ports[0]),
                            "--web-port",
                            str(ports[1]),
                        ]
                    )

                    def view() -> bytes:
                        with cast(
                            HTTPResponse,
                            urlopen(f"http://127.0.0.1:{ports[1]}/vnc.html", timeout=1),
                        ) as response:
                            return response.read()

                    for _ in range(90):
                        try:
                            self.assertIn(b"noVNC", await asyncio.to_thread(view))
                            break
                        except OSError:
                            if human.poll() is not None:
                                self.fail((root / "takeover.log").read_text()[-1500:])
                            await asyncio.sleep(0.1)
                    else:
                        self.fail("noVNC did not start")
                    package = shutil.which("playwright-mcp")
                    if package is None:
                        self.fail("Playwright MCP installation missing")
                    script = """
const { chromium } = require(process.argv[1]);
(async () => {
    const browser = await chromium.launch({executablePath:process.argv[2], chromiumSandbox:true});
    try {
        const page = await browser.newPage();
        await page.goto(process.argv[3]);
        await page.waitForFunction(() => document.querySelector('#noVNC_status').textContent.startsWith('Connected'), null, {timeout:10000});
        await page.locator('canvas').focus();
        await page.keyboard.press('Control+a');
        await page.keyboard.type('Human Takeover', {delay:50});
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
                    _ = await asyncio.to_thread(
                        subprocess.run,
                        [
                            "node",
                            "-e",
                            script,
                            str(
                                Path(package).resolve().parent
                                / "node_modules/playwright"
                            ),
                            str(chrome_executable()),
                            f"http://127.0.0.1:{ports[1]}/vnc_lite.html?password=testonly",
                        ],
                        check=True,
                        timeout=45,
                    )
                    _ = desktop.command("xdotool", "key", "ctrl+a", "ctrl+c")
                    self.assertEqual(
                        desktop.command("xclip", "-selection", "clipboard", "-out"),
                        b"Human Takeover",
                    )
                    denied = await client.call_tool("type_text", {"text": "revoked"})
                    self.assertTrue(denied.isError, denied.content)
                    with self.assertRaises(ValueError):
                        _ = policy.grant(60, 1)
                    self.assertNotIn(
                        test_text, (policy.directory / "audit.jsonl").read_text()
                    )

            asyncio.run(check())
