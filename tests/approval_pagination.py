"""Actionable approval pages and scoped history indexes on an upgraded standalone."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from pydantic import TypeAdapter

from api.main import application
from core.approvals import ACTION_BYTES, Approval
from core.control import Access, Control, Identity
from core.documents import Document, document, is_document, load_json, string_field
from core.history import ensure_indexes
from tests.control_runtime import ManagementFixture, platform
from tests.dashboard_runtime import serve
from tests.gui import chrome_executable
from tools.telegram_bot import Bot, Gateway
from workflows.team_store import ProjectStore

_CHROME = chrome_executable()


class ApprovalPageTests(ManagementFixture):
    def seed(self, ctl: Control, count: int, kind: str = "task") -> list[str]:
        ctx = ctl.context("p", self.root.name)
        rows = self.db.platform_actions if kind == "platform" else self.db.approvals
        ids = [f"{self.root.name}-{n:03d}" for n in range(count)]
        deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        docs: list[Document] = []
        for key in ids:
            ref = f"{kind}:{key}"
            docs.append(
                {
                    **Approval(self.db, ctx, ctl.policy, ref).scope,
                    "reference": ref,
                    "action_hash": "a" * 64,
                    "status": "WAITING_APPROVAL",
                    "expires_at": deadline,
                    "media_bytes": [b"private"],
                    "nonce": "private",
                    "active": True,
                    "snapshot": {"operation": "read", "task_id": key},
                }
            )
        _ = rows.insert_many(docs)
        return [f"{kind}:{key}" for key in ids]

    def access(self, ctl: Control) -> tuple[str, Access]:
        token = "approval-page-local-token" * 2
        return token, Access(
            tokens={hashlib.sha256(token.encode()).hexdigest(): ctl.actor},
            telegram={"701": ctl.actor},
            bot_id=17,
        )

    def test_active_pages_survive_expiry_decisions_and_cross_source_boundaries(self):
        ctl = self.control()
        refs = self.seed(ctl, 101)
        published = self.seed(ctl, 2, "platform")
        site = "site:" + self.root.name
        _ = self.db.workflow_runs.insert_one(
            {
                "principal_id": "peer",
                "project_id": "other",
                "queue": {
                    "state": "waiting_site",
                    "site": {
                        "reference": site,
                        "status": "WAITING_APPROVAL",
                        "action_hash": "b" * 64,
                    },
                },
            }
        )
        # A previously valid request can belong to an older binding of this project.
        self.addCleanup(
            self.db.workflow_runs.delete_one, {"queue.site.reference": site}
        )
        stale = published[0]
        _ = self.db.platform_actions.update_one(
            {"reference": stale}, {"$set": {"binding_hash": "retired"}}
        )
        member = Control(
            self.db,
            ctl.cfg,
            ctl.policy,
            Identity(principal="member", projects=frozenset({"p"})),
        )
        self.assertEqual(member.pending_count("p"), {"count": 0, "has_more": False})
        self.assertEqual(member.pending_page("p", summary=True), ([], None))
        token, access = self.access(ctl)
        with TestClient(
            application(self.db, ctl.cfg, ctl.policy, access),
            headers={"Authorization": "Bearer " + token},
        ) as client:

            def page(
                after: str | None = None, limit: int = 100
            ) -> tuple[list[str], str | None]:
                params = {"project": "p", "limit": str(limit)}
                if after is not None:
                    params["after"] = after
                response = client.get("/approvals", params=params)
                self.assertEqual(response.status_code, 200, response.text)
                items = TypeAdapter(list[Document]).validate_json(response.content)
                for row in items:
                    self.assertTrue(
                        {
                            "binding_hash",
                            "_id",
                            "active",
                            "media_bytes",
                            "nonce",
                        }.isdisjoint(row)
                    )
                return [
                    string_field(row, "reference") for row in items
                ], response.headers.get("X-Next-Cursor")

            first, after = page()
            self.assertEqual(first, refs[:100])
            self.assertIsNotNone(after)
            self.assertEqual(
                client.get("/approvals/count", params={"project": "p"}).json(),
                {"count": 100, "has_more": True},
            )
            _ = self.db.approvals.update_many(
                {"reference": {"$in": first}},
                {
                    "$set": {
                        "expires_at": datetime.now(timezone.utc) - timedelta(seconds=1),
                    }
                },
            )
            # An entire expired first page must never hide the next active request.
            self.assertEqual(page(), ([refs[-1], published[1], site], None))
            self.assertEqual(page(after), ([refs[-1], published[1], site], None))
            self.assertEqual(
                client.get("/approvals/count", params={"project": "p"}).json(),
                {"count": 3, "has_more": False},
            )
            summary = client.get(
                "/approvals", params={"project": "p", "summary": "true", "limit": 2}
            )
            self.assertEqual(
                [
                    row["reference"]
                    for row in TypeAdapter(list[Document]).validate_json(
                        summary.content
                    )
                ],
                [refs[-1], published[1]],
            )
            self.assertEqual(summary.headers.get("X-Next-Cursor"), page(limit=2)[1])
            one, after = page(limit=1)
            self.assertEqual(one, refs[-1:])
            _ = self.db.approvals.update_one(
                {"reference": refs[-1]}, {"$set": {"status": "REJECTED"}}
            )
            second, after = page(after, 1)
            self.assertEqual(second, published[1:])
            self.assertEqual(page(after, 1), ([site], None))
            self.assertEqual(page(site), ([], None))
            self.assertEqual(
                client.get(
                    "/approvals", params={"project": "p", "after": "garbage"}
                ).status_code,
                409,
            )

    def test_console_badge_and_list_do_not_download_business_snapshots(self):
        ctl = self.control()
        refs = self.seed(ctl, 10)
        note = "business evidence " + "a" * (66000 - len("business evidence "))
        _ = self.db.approvals.update_many(
            {"reference": {"$in": refs}}, {"$set": {"snapshot.parameters.note": note}}
        )
        token, access = self.access(ctl)
        app = application(self.db, ctl.cfg, ctl.policy, access)
        with TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
            full = client.get("/approvals", params={"project": "p"})
            count = client.get("/approvals/count", params={"project": "p"})
            summary = client.get(
                "/approvals", params={"project": "p", "summary": "true"}
            )
            self.assertGreater(len(full.content), 660000)
            self.assertEqual(count.json(), {"count": 10, "has_more": False})
            self.assertLess(len(count.content), 50)
            self.assertLess(len(summary.content), len(full.content) // 100)
            self.assertNotIn("business evidence", summary.text)
            self.assertEqual(
                [
                    string_field(row, "reference")
                    for row in TypeAdapter(list[Document]).validate_json(
                        summary.content
                    )
                ],
                refs,
            )

        with serve(app) as url, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(_CHROME))
            try:
                page = browser.new_page()
                requests: list[str] = []
                page.on(
                    "request",
                    lambda req: (
                        requests.append(req.url) if "/approvals" in req.url else None
                    ),
                )
                _ = page.goto(url)
                page.get_by_label("访问令牌").fill(token)
                page.get_by_role("button", name="登录", exact=True).click()
                badge = page.locator(".nav-item").filter(has_text="审批")
                expect(badge).to_contain_text("10")
                # Observe a second timer tick while a different page remains open.
                _ = page.wait_for_event(
                    "response",
                    predicate=lambda response: "/approvals/count?" in response.url,
                )
                self.assertGreaterEqual(len(requests), 2)
                self.assertEqual(
                    {urlsplit(value).path for value in requests}, {"/approvals/count"}
                )
                badge.click()
                expect(page.locator("button.row")).to_have_count(10)
                self.assertTrue(
                    any("/approvals?summary=true" in value for value in requests)
                )
                self.assertTrue(
                    all(
                        urlsplit(value).path == "/approvals/count"
                        or "/approvals?summary=true" in value
                        for value in requests
                    )
                )
                page.locator("button.row").first.click()
                expect(page.get_by_role("region", name="审批详情")).to_contain_text(
                    "business evidence"
                )
                _ = page.wait_for_event(
                    "response",
                    predicate=lambda response: (
                        "/approvals?summary=true" in response.url
                    ),
                )
                self.assertEqual(
                    sum("/approvals/task%3A" in value for value in requests), 1
                )
                _ = self.db.approvals.update_one(
                    {"reference": refs[0]}, {"$set": {"status": "REJECTED"}}
                )
                expect(page.get_by_role("region", name="审批详情")).to_have_count(
                    0, timeout=10000
                )
                expect(page.get_by_text("这项审批已经处理完毕、已过期或无法访问。")).to_be_visible()
            finally:
                browser.close()

    def test_telegram_continuation_and_console_navigation_and_deep_link(self):
        ctl = self.control()
        refs = self.seed(ctl, 101)
        token, access = self.access(ctl)
        with platform() as (endpoint, _, calls):
            gateway = Gateway(
                self.db, ctl.cfg, ctl.policy, access, Bot("fixture", endpoint)
            )

            def send(number: int, command: str) -> Document:
                gateway.message(
                    {
                        "update_id": number,
                        "message": {
                            "message_id": number,
                            "chat": {"id": 701, "type": "private"},
                            "from": {"id": 701, "is_bot": False},
                            "text": command,
                        },
                    }
                )
                return calls[-1]

            first = send(1, "/approvals")
            cursor_command = string_field(first, "caption").split("下一页：")[1]
            second = send(2, cursor_command)
            self.assertIn(refs[20], string_field(second, "document"))
            self.assertNotIn(refs[19], string_field(second, "document"))
        with (
            serve(application(self.db, ctl.cfg, ctl.policy, access)) as url,
            sync_playwright() as pw,
        ):
            browser = pw.chromium.launch(executable_path=str(_CHROME))
            try:
                page = browser.new_page()
                _ = page.goto(url)
                page.get_by_label("访问令牌").fill(token)
                page.get_by_role("button", name="登录", exact=True).click()
                page.get_by_role("button", name="审批", exact=True).click()
                expect(page.locator(".nav-item[aria-current=page]")).to_contain_text(
                    "100+"
                )
                page.get_by_role("button", name="下一页", exact=True).click()
                expect(page.locator("button.row")).to_have_count(1)
                expect(page.locator("button.row")).to_contain_text(refs[-1])
                page.get_by_role("button", name="上一页", exact=True).click()
                expect(page.locator("button.row")).to_have_count(100)
                _ = page.goto(url + "/#/p/approvals/" + refs[-1])
                expect(page.get_by_role("region", name="审批详情")).to_contain_text(
                    refs[-1]
                )
            finally:
                browser.close()

    def test_telegram_pages_large_snapshots_without_skips_or_premature_reviews(self):
        ctl = self.control()
        ctx = ctl.context("p", self.root.name)
        _ = self.db.workflow_runs.insert_one(
            {
                "_id": ctx.run_id,
                "kind": "team",
                "queue_binding": ctx.model_dump(mode="json"),
            }
        )
        payload = "资料" * 170000
        raw = json.dumps(
            {"operation": "read", "task_id": "check", "parameters": {"note": payload}},
            ensure_ascii=False,
        ).encode()
        self.assertLess(len(raw), ACTION_BYTES)
        refs = [f"task:{self.root.name}-{n:02d}" for n in range(18)]
        for ref in refs:
            _ = Approval(self.db, ctx, ctl.policy, ref).request(raw, 3600)
        # The ordinary API still returns every item on a single page.
        items, cursor = ctl.pending_page("p")
        self.assertEqual([doc["reference"] for doc in items], refs)
        self.assertIsNone(cursor)
        _, access = self.access(ctl)
        delivered: list[str] = []
        command = "/approvals"
        with platform() as (endpoint, _, calls):
            gateway = Gateway(
                self.db, ctl.cfg, ctl.policy, access, Bot("fixture", endpoint)
            )
            for number in range(51, 51 + len(refs)):
                gateway.message(
                    {
                        "update_id": number,
                        "message": {
                            "message_id": number,
                            "chat": {"id": 701, "type": "private"},
                            "from": {"id": 701, "is_bot": False},
                            "text": "/json " + command,
                        },
                    }
                )
                reply = calls[-1]
                attachment = string_field(reply, "document")
                self.assertLessEqual(len(attachment.encode()), 8 * 1024 * 1024)
                content = load_json(attachment)
                page = TypeAdapter(list[Document]).validate_python(
                    content["approvals"] if is_document(content) else content,
                    strict=True,
                )
                self.assertTrue(page)
                source = gateway.delivery_id(f"17/701/{number}")
                self.assertIsNotNone(
                    self.db.bot_deliveries.find_one({"_id": source, "status": "SENT"})
                )
                for item in page:
                    ref = string_field(item, "reference")
                    self.assertEqual(
                        document(document(item["snapshot"])["parameters"])["note"],
                        payload,
                    )
                    reviewed = self.db.bot_reviews.find_one({"_id": f"17/701/p/{ref}"})
                    self.assertEqual(reviewed and reviewed["delivery"], source)
                    delivered.append(ref)
                self.assertEqual(delivered, refs[: len(delivered)])
                if not is_document(content):
                    break
                self.assertIsNone(
                    self.db.bot_reviews.find_one(
                        {"_id": "17/701/p/" + refs[len(delivered)]}
                    )
                )
                command = string_field(content, "next")
                self.assertIn(command, string_field(reply, "caption"))
        self.assertEqual(delivered, refs)
        self.assertGreaterEqual(len(calls), 3)

    def test_single_compact_approval_with_deeply_nested_parameters(self):
        ctl = self.control()
        ctx = ctl.context("p", self.root.name)
        _ = self.db.workflow_runs.insert_one(
            {
                "_id": ctx.run_id,
                "kind": "team",
                "queue_binding": ctx.model_dump(mode="json"),
            }
        )
        nested: list[object] = [1] * 150000
        for _depth in range(60):
            nested = [nested]
        snapshot: Document = {
            "operation": "read",
            "task_id": "check",
            "parameters": {"nested": nested},
        }
        raw = json.dumps(snapshot, separators=(",", ":")).encode()
        self.assertLess(len(raw), ACTION_BYTES)
        self.assertGreater(len(json.dumps(snapshot, indent=2)), 16 * 1024 * 1024)
        ref = "task:" + self.root.name
        _ = Approval(self.db, ctx, ctl.policy, ref).request(raw, 3600)
        _, access = self.access(ctl)
        with platform() as (endpoint, _, calls):
            gateway = Gateway(
                self.db, ctl.cfg, ctl.policy, access, Bot("fixture", endpoint)
            )
            gateway.message(
                {
                    "update_id": 92,
                    "message": {
                        "message_id": 92,
                        "chat": {"id": 701, "type": "private"},
                        "from": {"id": 701, "is_bot": False},
                        "text": "/json /approval " + ref,
                    },
                }
            )
            body = string_field(calls[-1], "document")
            self.assertLess(len(body.encode()), ACTION_BYTES)
            self.assertEqual(
                TypeAdapter(list[Document]).validate_json(body)[0]["snapshot"], snapshot
            )
        self.assertIsNotNone(
            self.db.bot_deliveries.find_one(
                {
                    "_id": gateway.delivery_id("17/701/92"),
                    "status": "SENT",
                }
            )
        )

    def test_upgrade_from_v2_bounds_memory_and_inbox_reads(self):
        ctl = self.control()
        ctx = ctl.context("p", self.root.name)
        store = ProjectStore(self.db, ctx)
        scope = store.scope
        inbox = {
            **scope,
            "run_id": ctx.run_id,
            "recipient": "engineer",
            "consumed": False,
        }
        _ = self.db.project_memory.insert_many(
            [
                {"principal_id": "else", "project_id": "p", "version": n}
                for n in range(10000)
            ]
        )
        _ = self.db.agent_messages.insert_many(
            [{**inbox, "recipient": "else"} for _ in range(10000)]
        )
        _ = self.db.project_memory.insert_one(
            {**scope, "version": 10, "sections": {"project": "hello"}}
        )
        _ = self.db.agent_messages.insert_one({**inbox, "_id": "expected"})
        _ = self.db.controller_upgrades.update_one(
            {"_id": "history-indexes-v2"}, {"$set": {"installed": True}}, upsert=True
        )
        ensure_indexes(self.db)
        ensure_indexes(self.db)
        self.assertEqual(store.memory()["version"], 10)
        self.assertEqual([row["_id"] for row in store.inbox("engineer")], ["expected"])
        for query in (
            {
                "find": "project_memory",
                "filter": scope,
                "sort": {"version": -1},
                "limit": 1,
            },
            {"find": "agent_messages", "filter": inbox, "sort": {"_id": 1}},
        ):
            explanation = document(
                self.db.command("explain", query, verbosity="executionStats")
            )
            stats = document(explanation["executionStats"])
            self.assertEqual(stats["nReturned"], 1)
            self.assertEqual(stats["totalDocsExamined"], 1)
            self.assertEqual(stats["totalKeysExamined"], 1)
