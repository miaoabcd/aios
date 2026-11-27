"""Exercise the built console through Chromium on a real, private XFCE desktop."""

import hashlib
import json
import os
import socket
import subprocess
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import cast
from unittest.mock import patch

import uvicorn
from fastapi import FastAPI
from playwright.sync_api import expect, sync_playwright

from api.main import application
from core.approvals import Approval
from core.control import Access
from core.controller_config import Config
from core.documents import string_field
from tests.gui import chrome_executable, private_desktop
from tests.team_runtime import CollaborationFixture


@contextmanager
def serve(app: FastAPI) -> Generator[str, None, None]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, log_level="error")
        )
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            if not server.started:
                raise RuntimeError("Local API did not start")
            yield f"http://127.0.0.1:{cast(tuple[str, int], listener.getsockname())[1]}"
        finally:
            server.should_exit = True
            thread.join(10)


class DashboardTests(CollaborationFixture):
    def test_browser_project_task_approval_and_takeover(self):
        policy = self.policy()
        cfg = self.cfg
        _ = self.setup_team(policy, "probe")
        token = "console-local-fixture-token-for-browser"
        access = Access.model_validate(
            {
                "tokens": {
                    hashlib.sha256(token.encode()).hexdigest(): {
                        "principal": cfg.principal_id,
                        "projects": ["p"],
                        "admin": True,
                    }
                }
            }
        )
        with (
            patch.dict(os.environ, {"AIOS_STATE_DIR": str(self.root / "state")}),
            private_desktop(self.root) as desktop,
        ):
            resource = f"desktop:{desktop.policy.display}"
            token_file = self.root / "worker.grant"
            _ = token_file.write_text(desktop.policy.grant(180, 20))
            password = self.root / "vncpasswd"
            _ = subprocess.run(
                ["x11vnc", "-storepasswd", "testonly", str(password)],
                check=True,
                capture_output=True,
            )
            with socket.socket() as rfb, socket.socket() as web:
                rfb.bind(("127.0.0.1", 0))
                web.bind(("127.0.0.1", 0))
                ports = [cast(tuple[str, int], s.getsockname())[1] for s in (rfb, web)]
            raw = cfg.model_dump(mode="json")
            raw["project_tools"] = {
                "p": {
                    resource: {
                        "root": str(self.root),
                        "grant_file": str(token_file),
                        "viewer_password_file": str(password),
                        "rfb_port": ports[0],
                        "web_port": ports[1],
                    }
                }
            }
            cfg = Config.model_validate_json(json.dumps(raw))
            with (
                serve(application(self.db, cfg, policy, access)) as url,
                sync_playwright() as pw,
            ):
                browser = pw.chromium.launch(
                    executable_path=str(chrome_executable()),
                    headless=False,
                    env={
                        **os.environ,
                        "DISPLAY": desktop.env["DISPLAY"],
                        "XAUTHORITY": desktop.env["XAUTHORITY"],
                    },
                )
                try:
                    page = browser.new_page()
                    page.set_default_timeout(12000)
                    _ = page.goto(url)
                    page.get_by_label("访问令牌").fill(token)
                    page.get_by_role("button", name="登录", exact=True).click()
                    page.get_by_text("创建项目", exact=True).click()
                    page.get_by_label("项目 ID").fill("console-created")
                    page.get_by_role("button", name="创建", exact=True).click()
                    expect(page.get_by_label("当前项目")).to_have_value(
                        "console-created"
                    )
                    _ = page.get_by_label("当前项目").select_option("p")
                    page.get_by_placeholder("希望智能体完成什么任务？").fill(
                        "summarize the admitted material"
                    )
                    page.get_by_role("button", name="提交任务").click()
                    first = page.locator("button.row").first
                    first.click()
                    page.get_by_role("button", name="运行", exact=True).click()
                    expect(first).to_contain_text("completed", timeout=25000)
                    first.click()
                    page.get_by_role("button", name="查看成果").click()
                    expect(page.locator("article pre")).to_contain_text(
                        "worker_results", timeout=25000
                    )
                    row = self.db.workflow_runs.find_one(
                        {
                            "principal_id": cfg.principal_id,
                            "project_id": "p",
                            "kind": "team",
                        }
                    )
                    assert row
                    action = Approval(
                        self.db,
                        cfg.context("p", string_field(row, "request_id")),
                        policy,
                        "task:visible",
                    )
                    _ = action.request(
                        json.dumps(
                            {
                                "operation": "export",
                                "task_id": "visible",
                                "parameters": {"format": "csv"},
                            }
                        ).encode(),
                        80,
                    )
                    page.get_by_role("button", name="审批", exact=True).click()
                    page.get_by_role("button", name="task:visible", exact=False).click()
                    expect(page.locator("article pre")).to_contain_text("csv")
                    page.get_by_role("button", name="批准此版本").click()
                    expect(page.locator("button.row")).to_have_count(0)
                    self.assertEqual(action.show()["status"], "APPROVED")
                    page.get_by_role("button", name="桌面", exact=True).click()
                    page.get_by_role("button", name=resource, exact=False).click()
                    page.get_by_role("button", name="查看截图").click()
                    expect(page.get_by_alt_text("授权桌面截图")).to_be_visible()
                    with page.context.expect_page() as opened:
                        page.get_by_role("button", name="接管桌面").click()
                    viewer = opened.value
                    expect(viewer).to_have_title("noVNC")
                    with (
                        self.assertRaises(ValueError),
                        desktop.policy.action(token_file.read_text(), "screenshot"),
                    ):
                        self.fail("Worker retained desktop control")
                    page.get_by_role("button", name="结束接管").click()
                    page.get_by_role("button", name="事件", exact=True).click()
                    expect(page.locator("button.row").first).to_be_visible()
                finally:
                    browser.close()
