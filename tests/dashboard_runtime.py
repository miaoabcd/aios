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
from playwright.sync_api import Page, Route, expect, sync_playwright

from api.main import application
from core.antigravity import ORIGIN
from core.approvals import Approval
from core.control import Access, Control, Identity
from core.controller_config import Config
from core.documents import document, string_field
from core.team_policy import Agent
from tests.gui import chrome_executable, private_desktop
from tests.team_runtime import CollaborationFixture
from tools.computer_use.xfce_browser import SOCKET_NAME
from tools.desktop_control import Viewers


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
    def test_studio_lost_response_reuses_one_request(self):
        token = "studio-console" * 4
        actor = Identity(principal=self.cfg.principal_id, projects=frozenset({"p"}))
        access = Access(tokens={hashlib.sha256(token.encode()).hexdigest():actor})
        calls: list[str] = []

        def studio(route: Route) -> None:
            if route.request.method == "GET":
                route.fulfill(json={"enabled":True, "can_render":True, "help":"", "items":[]})
            else:
                calls.append(route.request.url)
                route.fulfill(status=502, json={"detail":"offline"})

        with (patch.dict(os.environ, {"AIOS_STATE_DIR": str(self.root / "state")}),
              serve(application(self.db, self.cfg, self.policy(), access)) as url, sync_playwright() as pw):
            browser = pw.chromium.launch(executable_path=str(chrome_executable()))
            try:
                page = browser.new_page()
                page.set_default_timeout(5000)
                _ = page.route("**/projects/p/studio**", studio)
                _ = page.goto(url)
                page.get_by_label("访问令牌").fill(token)
                page.get_by_role("button", name="登录", exact=True).click()
                page.get_by_role("button", name="制作台", exact=True).click()
                submit = page.get_by_role("button", name="生成分镜和提示词")
                for brief in ("test", "test", "changed"):
                    page.get_by_label("创意简报").fill(brief)
                    submit.click()
                    expect(submit).to_be_enabled()
                self.assertEqual(calls[0], calls[1])
                self.assertNotEqual(calls[1], calls[2])
            finally:
                browser.close()

    def test_ended_site_tasks_and_blocked_dependency_in_console(self):
        token = "terminal-filter" * 4
        principal = "terminal-filter-member"
        cfg = self.cfg.model_copy(update={"principal_id": principal})
        access = Access(tokens={hashlib.sha256(token.encode()).hexdigest():
                                Identity(principal=principal, projects=frozenset({"p"}))})
        labels = {"site_access_revoked": "网站授权已撤销", "site_access_unavailable": "项目浏览器不可用",
                  "dependency_failed": "前置任务未成功", "future_outcome": "future_outcome"}
        for outcome in labels:
            ctx = cfg.context("p", outcome)
            _ = self.db.workflow_runs.insert_one({
                "_id": ctx.run_id, "request_id": ctx.request_id, "principal_id": principal, "project_id": "p",
                "kind": "team", "mode": "single", "team_roles": {}, "queue_binding": ctx.model_dump(mode="json"),
                "queue": {"state": "done", "outcome": outcome, "created": 1, "failed_dependency": "parent-1"},
            })
        with (patch.dict(os.environ, {"AIOS_STATE_DIR": str(self.root / "state")}),
              serve(application(self.db, cfg, self.policy(), access)) as url, sync_playwright() as pw):
            browser = pw.chromium.launch(executable_path=str(chrome_executable()))
            try:
                page = browser.new_page()
                _ = page.goto(url)
                page.get_by_label("访问令牌").fill(token)
                page.get_by_role("button", name="登录", exact=True).click()
                page.get_by_role("button", name="任务", exact=True).click()
                filters = page.get_by_role("group", name="按状态筛选")
                filters.get_by_role("button", name="已结束").click()
                expect(page.locator("button.row")).to_have_count(4)
                for request, label in labels.items():
                    item = page.locator("button.row").filter(has_text=request)
                    expect(item).to_contain_text(label)
                    item.click()
                    detail = page.get_by_role("region", name="任务详情")
                    expect(detail).to_contain_text(label)
                    expect(detail.get_by_role("button", name="取消任务")).to_have_count(0)
                filters.get_by_role("button", name="进行中").click()
                expect(page.locator("button.row")).to_have_count(0)
            finally:
                browser.close()

    def test_superuser_assigns_project_in_console(self):
        tokens = {role: role * 40 for role in ("admin", "reader")}
        access = Access.model_validate(
            {
                "tokens": {
                    hashlib.sha256(token.encode()).hexdigest(): {
                        "principal": role,
                        "admin": role == "admin",
                        "projects": ["p"] if role == "admin" else [],
                    }
                    for role, token in tokens.items()
                }
            }
        )
        with (
            patch.dict(os.environ, {"AIOS_STATE_DIR": str(self.root / "state")}),
            serve(
                application(self.db, self.cfg, self.policy("http://127.0.0.1"), access)
            ) as url,
            sync_playwright() as pw,
        ):
            browser = pw.chromium.launch(
                executable_path=str(chrome_executable()), headless=True
            )
            try:
                page = browser.new_page()

                def login(client: Page, role: str) -> None:
                    client.get_by_label("访问令牌").fill(tokens[role])
                    client.get_by_role("button", name="登录", exact=True).click()

                _ = page.goto(url)
                login(page, "admin")
                _ = page.get_by_label("当前项目").select_option("p")
                page.get_by_role("button", name="项目成员", exact=True).click()
                page.get_by_role("button", name="分配给 reader", exact=True).click()
                expect(
                    page.get_by_role("button", name="收回 reader", exact=True)
                ).to_be_visible()
                member = browser.new_page()
                _ = member.goto(url)
                login(member, "reader")
                expect(member.get_by_label("当前项目")).to_have_value("p")
                expect(
                    member.get_by_role("button", name="创建项目", exact=True)
                ).to_have_count(0)
                expect(
                    member.get_by_role("button", name="项目成员", exact=True)
                ).to_have_count(0)
                member.get_by_role("button", name="项目技能", exact=True).click()
                member.get_by_label("SKILL.md 或 ZIP 技能包").set_input_files({
                    "name": "SKILL.md", "mimeType": "text/markdown",
                    "buffer": b"---\nname: console-style\ndescription: Console upload\n---\nApply the template.\n",
                })
                member.get_by_role("button", name="上传并安装", exact=True).click()
                expect(member.get_by_text("console-style", exact=True)).to_be_visible()
                page.get_by_role("button", name="收回 reader", exact=True).click()
                expect(
                    page.get_by_role("button", name="分配给 reader", exact=True)
                ).to_be_visible()
                _ = member.reload()
                login(member, "reader")
                expect(member.get_by_text("暂无已分配项目", exact=True)).to_be_visible()
                expect(member.get_by_label("任务内容")).to_have_count(0)
            finally:
                browser.close()
                _ = self.db.project_assignments.delete_many(
                    {"principal": "reader", "name": "p"}
                )

    def test_limits_are_unlimited_by_default_and_scoped_to_the_selected_project(self):
        cfg = self.cfg
        other = cfg.projects["p"].model_copy(
            update={"project_id": "other", "project": self.root / "other"}
        )
        cfg = cfg.model_copy(update={"projects": {**cfg.projects, "other": other}})
        tokens = {role: role * 40 for role in ("admin", "reader")}
        access = Access.model_validate(
            {
                "tokens": {
                    hashlib.sha256(token.encode()).hexdigest(): {
                        "principal": role,
                        "projects": ["p", "other"],
                        "admin": role == "admin",
                    }
                    for role, token in tokens.items()
                }
            }
        )
        policy = self.policy("http://127.0.0.1")
        policy.agents["gemini"] = Agent(
            engine="gemini", home=self.root / "gemini", model_origin=ORIGIN,
            roles=frozenset({"researcher"}), max_concurrent=1, max_calls=100,
        )
        with (
            serve(
                application(self.db, cfg, policy, access)
            ) as url,
            sync_playwright() as pw,
        ):
            browser = pw.chromium.launch(
                executable_path=str(chrome_executable()), headless=True
            )
            try:
                page = browser.new_page()
                _ = page.goto(url)
                page.get_by_label("访问令牌").fill(tokens["admin"])
                page.get_by_role("button", name="登录", exact=True).click()
                current = page.get_by_label("当前项目")
                _ = current.select_option("p")
                page.get_by_role("button", name="项目 Worker", exact=True).click()
                inherit = page.get_by_label("使用部署默认 Worker 配置")
                expect(inherit).to_be_checked()
                inherit.uncheck()
                codex = page.get_by_role("group", name="codex · codex", exact=True)
                model = codex.get_by_label("模型 ID")
                effort = codex.get_by_label("推理强度（effort）")
                model.fill("project-model")
                _ = effort.select_option("low")
                gemini = page.get_by_role("group", name="gemini · gemini", exact=True)
                gemini_model = gemini.get_by_label("模型 ID")
                gemini_effort = gemini.get_by_label("推理强度（effort）")
                _ = gemini_model.select_option("gemini-4-neon")
                _ = gemini_effort.select_option("xhigh")
                _ = gemini_model.select_option("gemini-4-carbon")
                expect(gemini_effort.locator("option[value=xhigh]")).to_have_count(0)
                expect(gemini_effort).to_have_value("")
                _ = gemini_effort.select_option("high")
                page.get_by_role("button", name="保存项目 Worker").click()
                expect(page.get_by_role("status")).to_have_text("已保存，新任务将使用此配置。")
                _ = current.select_option("other")
                expect(inherit).to_be_checked()
                expect(effort).to_have_value("")
                _ = current.select_option("p")
                expect(model).to_have_value("project-model")
                expect(effort).to_have_value("low")
                expect(gemini_model).to_have_value("gemini-4-carbon")
                expect(gemini_effort).to_have_value("high")
                page.get_by_role("button", name="模型与数据权限", exact=True).click()
                data = page.get_by_role("group", name="允许发送给规划模型和 Worker 的资料", exact=True)
                inheritance = data.get_by_label("继承部署策略")
                expect(inheritance).to_be_checked()
                inheritance.uncheck()
                data.get_by_label("内部资料").uncheck()
                data.get_by_label("受限资料").uncheck()
                page.get_by_role("button", name="保存权限").click()
                expect(page.get_by_text("项目模型与数据权限已保存", exact=True)).to_be_visible()
                _ = current.select_option("other")
                expect(inheritance).to_be_checked()
                _ = current.select_option("p")
                expect(inheritance).not_to_be_checked()
                expect(data.get_by_label("内部资料")).not_to_be_checked()
                expect(data.get_by_label("公开资料")).to_be_checked()
                limits = page.get_by_role("button", name="项目限额", exact=True)
                limits.click()
                calls = page.get_by_label("每日调用上限")
                events = page.get_by_label("每日事件上限")
                disk = page.get_by_label("磁盘上限", exact=True)
                save = page.get_by_role("button", name="保存限额")
                expect(calls).to_have_value("")
                expect(events).to_have_value("")
                expect(disk).to_have_value("")
                budget = self.db.project_limits
                initial = budget.count_documents({})
                calls.fill("9223372036854775807")
                events.fill("0")
                save.click()
                expect(page.get_by_role("status")).to_have_text("项目限额已保存")
                self.assertEqual(budget.count_documents({}), initial + 1)
                self.assertIsNotNone(
                    budget.find_one(
                        {"limits.daily_calls": 2**63 - 1, "limits.daily_events": 0}
                    )
                )
                _ = current.select_option("other")
                expect(calls).to_have_value("")
                expect(events).to_have_value("")
                self.assertEqual(budget.count_documents({}), initial + 1)
                _ = current.select_option("p")
                expect(calls).to_have_value("9223372036854775807")
                expect(events).to_have_value("0")
                disk.fill("1")
                save.click()
                expect(page.get_by_role("alert")).to_contain_text("专用卷")
                expect(disk).to_have_value("1")
                page.get_by_role("button", name="全部设为不限额").click()
                save.click()
                expect(page.get_by_role("status")).to_have_text("项目限额已保存")
                page.get_by_role("button", name="重新加载").click()
                expect(calls).to_have_value("")
                expect(events).to_have_value("")
                self.assertIsNotNone(
                    budget.find_one(
                        {
                            "limits": {
                                "daily_calls": None,
                                "daily_events": None,
                                "disk_bytes": None,
                            }
                        }
                    )
                )
                models = page.get_by_role("button", name="模型", exact=True)
                models.click()
                model_calls = page.get_by_label("模型组每日调用上限")
                save_model = page.get_by_role("button", name="保存调用上限")
                expect(model_calls).to_have_value("")
                model_calls.fill("0")
                save_model.click()
                expect(page.get_by_text("当前上限为 0 次", exact=False)).to_be_visible()
                _ = current.select_option("other")
                expect(model_calls).to_have_value("0")
                model_calls.fill("")
                save_model.click()
                expect(page.get_by_text("当前不限额", exact=False)).to_be_visible()
                page.get_by_role("button", name="退出登录").click()
                page.get_by_label("访问令牌").fill(tokens["reader"])
                page.get_by_role("button", name="登录", exact=True).click()
                expect(current).to_be_visible()
                expect(limits).to_have_count(0)
                models.click()
                expect(
                    page.get_by_role("heading", name="模型", exact=True)
                ).to_be_visible()
                expect(model_calls).to_have_count(0)
            finally:
                browser.close()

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
            patch("core.control.managed_projects_root", return_value=self.root / "agentWorks"),
            private_desktop(self.root) as desktop,
        ):
            resource = f"desktop:{desktop.policy.display}"
            token_file = self.root / "worker.grant"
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
            site = self.root / "desk-site"
            site.mkdir()
            _ = (site / "index.html").write_text("<title>Private desk material</title>")
            raw["project_tools"] = {
                "p": {
                    "browser:p": {
                        "root": str(self.root / "browsers"),
                        "site": str(site),
                        "chrome": str(chrome_executable()),
                    },
                    resource: {
                        "root": str(self.root),
                        "grant_file": str(token_file),
                        "viewer_password_file": str(password),
                        "rfb_port": ports[0],
                        "web_port": ports[1],
                    },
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
                    page.get_by_role("button", name="项目权限", exact=True).click()
                    writer = page.get_by_label("LibreOffice Writer")
                    expect(writer).not_to_be_checked()
                    writer.check()
                    websites = page.get_by_label("允许访问的 HTTPS 网站")
                    websites.fill("http://127.0.0.1")
                    page.get_by_role("button", name="保存权限").click()
                    expect(page.get_by_role("alert")).to_contain_text("公网 HTTPS")
                    websites.fill(
                        "https://one.example.org\nhttps://two.example.org:8443/"
                    )
                    page.get_by_role("button", name="保存权限").click()
                    expect(page.get_by_role("status")).to_have_text("项目权限已保存")
                    page.get_by_role("button", name="重新加载").click()
                    expect(writer).to_be_checked()
                    expect(websites).to_have_value(
                        "https://one.example.org\nhttps://two.example.org:8443"
                    )
                    page.get_by_text("创建项目", exact=True).click()
                    page.get_by_label("项目 ID").fill("console-created")
                    page.get_by_role("button", name="创建", exact=True).click()
                    expect(page.get_by_label("当前项目")).to_have_value(
                        "console-created"
                    )
                    expect(
                        page.get_by_role("group", name="项目已创建").locator("code")
                    ).to_have_text(str(self.root / "agentWorks/console-created"))
                    expect(
                        page.get_by_text("此项目尚未登记浏览器或桌面资源。")
                    ).to_be_visible()
                    _ = page.get_by_label("当前项目").select_option("p")
                    expect(writer).to_be_checked()
                    page.get_by_role("button", name="任务", exact=True).click()
                    page.get_by_placeholder("希望智能体完成什么任务？").fill(
                        "summarize the admitted material"
                    )
                    # A single worker takes the chosen role even when no worker is named.
                    page.get_by_role("button", name="高级选项").click()
                    grade = page.get_by_label("资料等级")
                    expect(grade).to_have_value("public")
                    _ = grade.select_option("internal")
                    _ = page.get_by_label("协作模式").select_option("single")
                    _ = page.get_by_label("指定角色").select_option("researcher")
                    expect(page.get_by_label("Worker ID")).to_have_value("")
                    page.get_by_role("button", name="提交任务").click()
                    # A submitted task opens its own detail panel and stays open while it runs.
                    detail = page.get_by_role("region", name="任务详情")
                    first = page.locator("button.row").first
                    expect(first).to_contain_text("summarize the admitted material")
                    expect(grade).to_have_value("public")
                    expect(first).to_have_attribute("aria-current", "true")
                    page.get_by_role("button", name="立即运行", exact=True).click()
                    expect(first).to_contain_text("已完成", timeout=25000)
                    expect(detail).to_contain_text("执行进度")
                    stages_url = "**/stages?*"
                    _ = page.route(stages_url, lambda route: route.fulfill(status=503, body="unavailable"))
                    page.get_by_role("button", name="桌面", exact=True).click()
                    page.get_by_role("button", name="任务", exact=True).click()
                    page.locator("button.row").first.click()
                    expect(detail).to_contain_text("阶段加载失败")
                    page.unroute(stages_url)
                    detail.get_by_role("button", name="重试", exact=True).click()
                    expect(detail).not_to_contain_text("阶段加载失败")
                    page.get_by_text("原始成果数据").click()
                    expect(
                        page.get_by_role("region", name="任务成果").locator("pre")
                    ).to_contain_text("worker_results", timeout=25000)
                    row = self.db.workflow_runs.find_one(
                        {
                            "principal_id": cfg.principal_id,
                            "project_id": "p",
                            "kind": "team",
                        }
                    )
                    assert row
                    self.assertEqual(document(row["team_request"])["data_class"], "internal")
                    self.assertEqual(
                        document(row["team_request"]).get("single_role"), "researcher"
                    )
                    self.assertEqual(list(document(row["team_roles"])), ["researcher"])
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
                    expect(
                        page.get_by_role("region", name="审批详情")
                    ).to_contain_text("csv")
                    page.get_by_role("button", name="批准此版本").click()
                    expect(page.locator("button.row")).to_have_count(0)
                    self.assertEqual(action.show()["status"], "APPROVED")
                    page.get_by_role("button", name="桌面", exact=True).click()
                    expect(page.get_by_role("region", name=resource)).to_be_visible()
                    with page.expect_response(
                        lambda r: "/screenshot?" in r.url
                    ) as missing_grant:
                        page.get_by_role("button", name="查看截图").click()
                    self.assertEqual(missing_grant.value.status, 409)
                    expect(page.get_by_role("alert")).to_contain_text("接管桌面")
                    _ = token_file.write_text(desktop.policy.grant(180, 20))
                    page.get_by_role("button", name="查看截图").click()
                    expect(page.get_by_alt_text("授权桌面截图")).to_be_visible()
                    expect(page.get_by_role("alert")).to_have_count(0)
                    with page.context.expect_page() as opened:
                        page.get_by_role("button", name="接管桌面").click()
                    viewer = opened.value
                    expect(viewer).to_have_title("noVNC")
                    expect(viewer.locator("#noVNC_password_input")).to_be_visible()
                    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
                        peer.settimeout(5)
                        peer.connect(
                            str(desktop.policy.directory / "home" / SOCKET_NAME)
                        )
                        peer.sendall(b"https://outside.invalid/")
                        self.assertEqual(peer.recv(8), b"denied")
                    # exo-open detaches the helper. Keep its desktop namespace alive.
                    with subprocess.Popen(
                        [
                            *desktop.sandbox(),
                            "--",
                            "sh",
                            "-c",
                            "exo-open --launch WebBrowser && cat >/dev/null",
                        ],
                        stdin=subprocess.PIPE,
                    ) as launcher:
                        try:
                            deadline = time.monotonic() + 20
                            while b"Private desk material" not in desktop.command(
                                "wmctrl", "-l"
                            ):
                                if (
                                    launcher.poll() is not None
                                    or time.monotonic() >= deadline
                                ):
                                    self.fail(
                                        "XFCE browser did not show the project page"
                                    )
                                time.sleep(0.1)
                        finally:
                            _ = launcher.communicate(timeout=5)
                    with (
                        self.assertRaises(ValueError),
                        desktop.policy.action(token_file.read_text(), "screenshot"),
                    ):
                        self.fail("Worker retained desktop control")
                    page.get_by_role("button", name="结束接管").click()
                    deadline = time.monotonic() + 12
                    while b"Private desk material" in desktop.command("wmctrl", "-l"):
                        if time.monotonic() >= deadline:
                            self.fail("Browser outlived human takeover")
                        time.sleep(0.1)
                    page.get_by_role("button", name="事件", exact=True).click()
                    expect(
                        page.get_by_role("table", name="事件").locator("tbody tr").first
                    ).to_be_visible()
                finally:
                    browser.close()
            member = Identity(principal="viewer-member", projects=frozenset({"p"}))
            accounts = Access(tokens={}, telegram={"901": member})
            admin = Control(self.db, cfg, policy, next(iter(access.tokens.values())))
            member_ctl = Control(self.db, cfg, policy, member)
            viewers = Viewers()
            self.addCleanup(viewers.close)
            _ = admin.assign("p", member.principal, True, accounts)
            _ = viewers.take(member_ctl, "p", resource)
            child, = viewers.children.values()
            other = admin.viewer_leases(member.principal, "unrelated") / "active.lease"
            other.parent.mkdir(parents=True, mode=0o700)
            other.touch(mode=0o600)
            _ = admin.assign("p", member.principal, False, accounts)
            _ = child.wait(timeout=12)
            self.assertTrue(other.is_file())
            _ = desktop.policy.grant(30, 1)
            _ = admin.assign("p", member.principal, True, accounts)
            _ = viewers.take(member_ctl, "p", resource)
            child, = viewers.children.values()
            _ = viewers.release(admin, "p", resource)
            self.assertIsNotNone(child.poll())
            with socket.socket() as occupied:
                occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                occupied.bind(("127.0.0.1", ports[1]))
                occupied.listen()
                with self.assertRaisesRegex(ValueError, "failed to acquire"):
                    _ = viewers.take(member_ctl, "p", resource)
