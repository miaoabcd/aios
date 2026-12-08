"""Operator first visits use the same approval queue as Telegram and the dashboard."""

import asyncio
import hashlib
import os
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from api.main import application
from core.browser_access import SitePermissionsBusy, resume_site_requests
from core.control import Access, Control, Identity
from core.documents import document, string_field
from core.project_permissions import (
    MAX_BROWSER_ORIGINS,
    BrowserSites,
    PermissionEdit,
    Permissions,
    SiteCapacity,
    allows_navigation,
    grant_requested_site,
    session_permissions,
)
from core.team_policy import TeamRequest
from tests.control_runtime import platform
from tests.team_runtime import CollaborationFixture
from tools.browser.server import requestable_origin
from tools.telegram_bot import Bot, Gateway
from workflows.collaboration import Collaboration
from workflows.scheduling import Scheduler


class BrowserApprovalTests(CollaborationFixture):
    def test_first_visit(self):
        site = self.root / "site"
        site.mkdir()
        _ = (site / "index.html").write_text("<h1>Observation-7261</h1>")
        settings = self.root / "agentWorks/p/settings"
        cfg = self.cfg.model_copy(update={"permission_roots": {"p": settings}})
        _ = (self.root / "controller.json").write_text(cfg.model_dump_json())
        self.bind_browser(site, "Observation-7261")
        cfg, policy = self.cfg, self.policy()
        owner = Identity(principal=cfg.principal_id, projects=frozenset({"p"}))
        ctl = Control(self.db, cfg, policy, owner)
        admin = Control(
            self.db,
            cfg,
            policy,
            owner.model_copy(update={"principal": "admin", "admin": True}),
        )
        peer = Control(
            self.db, cfg, policy, owner.model_copy(update={"principal": "peer"})
        )
        service = Control(
            self.db, cfg, policy, owner.model_copy(update={"service": True})
        )
        live = os.environ.get("AIOS_TEST_PUBLIC_BROWSER") == "1"
        origin = "https://example.org" if live else "https://1.1.1.1"
        url = origin + "/?approval-test=private-query"
        tools = cfg.tool_servers()["p"]
        empty = Permissions(
            browsers={"browser:alpha": BrowserSites(local=False, origins=())},
            desktops={},
        )
        _ = admin.permissions(
            "p",
            PermissionEdit(revision=admin.permissions("p").revision, permissions=empty),
        )

        def submit(request: str, address: str):
            team = Collaboration(self.db, cfg.context("p", request), policy)
            _ = team.submit(
                TeamRequest(
                    objective="Visit " + address,
                    kind="browser",
                    resources=("browser:alpha",),
                    assignments={"operator": "claude"},
                ),
                tools,
            )
            self.assertEqual(self.dispatch(team), "waiting_site")
            ticket = document(team.status()["site"])
            self.assertNotIn("private-query", str(ticket))
            return (
                team,
                string_field(ticket, "reference"),
                string_field(ticket, "action_hash"),
            )

        team, ref, sha = submit("first-visit", url)
        self.assertEqual(
            document(ctl.approval("p", ref).show()["snapshot"])["origin"], origin
        )
        self.assertIn(ref, str(ctl.pending("p")))
        self.assertIn(ref, str(admin.pending("p")))
        self.assertNotIn(ref, str(peer.pending("p")))
        with self.assertRaises(ValueError):
            _ = peer.approval("p", ref)
        with self.assertRaises(PermissionError):
            _ = service.approval("p", ref)
        with self.assertRaises(ValueError):
            _ = ctl.approval("p", ref).decide("approve", "stale")
        self.assertNotIn(
            origin, admin.permissions("p").permissions.browsers["browser:alpha"].origins
        )

        rejected, other, other_hash = submit("another-task", "https://8.8.8.8/")
        token = "local-browser-approval-test-token-" * 2
        access = Access(
            tokens={hashlib.sha256(token.encode()).hexdigest(): admin.actor},
            telegram={"801": owner},
            bot_id=81,
        )
        with TestClient(
            application(self.db, cfg, policy, access),
            headers={"Authorization": "Bearer " + token},
        ) as http:
            self.assertIn(other, http.get("/approvals", params={"project": "p"}).text)
            self.assertEqual(
                http.post(
                    "/approvals/" + other + "/reject",
                    params={"project": "p"},
                    json={"action_hash": other_hash},
                ).status_code,
                200,
            )

        self.assertEqual(rejected.status()["status"], "site_access_rejected")
        with self.assertRaises(ValueError):
            _ = ctl.approval("p", other)

        with platform() as (transport, _, calls):
            gateway = Gateway(self.db, cfg, policy, access, Bot("fixture", transport))

            def send(number: int, text: str) -> str:
                gateway.message(
                    {
                        "update_id": number,
                        "message": {
                            "message_id": number,
                            "chat": {"id": 801, "type": "private"},
                            "from": {"id": 801, "is_bot": False},
                            "text": text,
                        },
                    }
                )
                return string_field(calls[-1], "text")

            self.assertNotIn("APPROVED", send(1, "/approve " + ref))
            self.assertIn(origin, send(2, "/approval " + ref))
            self.assertIn("APPROVED", send(3, "/approve " + ref))

        with self.assertRaises(ValueError):
            _ = ctl.approval("p", ref).decide("reject", sha)
        with session_permissions(settings, "p"):
            resume_site_requests(self.db, cfg, "p")
            self.assertEqual(team.status()["status"], "waiting_site")
        _ = ctl.task("p", team.ctx.run_id, "pause")
        resume_site_requests(self.db, cfg, "p")
        self.assertEqual(team.status()["status"], "paused")

        self.assertEqual(
            Scheduler(self.db, resource_root=cfg.resource_root).control(
                team.ctx, "resume"
            ),
            "queued",
        )

        view = admin.permissions("p")
        self.assertEqual(view.permissions.browsers["browser:alpha"].origins, (origin,))
        self.assertNotIn(ref, str(ctl.pending("p")))
        self.assertTrue((settings / "permissions/p.json").is_file())
        self.assertFalse((cfg.resource_root / "permissions/p.json").exists())
        if live:
            self.assertEqual(self.dispatch(team), "completed")
            self.assertIn("Example Domain", str(team.result()))
            again = Collaboration(self.db, cfg.context("p", "repeat-visit"), policy)
            _ = again.submit(
                TeamRequest(
                    objective="Visit " + origin + "/",
                    kind="browser",
                    resources=("browser:alpha",),
                    assignments={"operator": "claude"},
                ),
                tools,
            )
            self.assertEqual(self.dispatch(again), "completed")
            self.assertIn("Example Domain", str(again.result()))
            self.assertNotIn("site", document(again.record()["queue"]))

        _ = admin.permissions(
            "p",
            PermissionEdit(
                revision=view.revision, permissions=cfg.gui_permissions("p")
            ),
        )
        resume_site_requests(self.db, cfg, "p")
        self.assertNotIn(
            origin, admin.permissions("p").permissions.browsers["browser:alpha"].origins
        )

        cancelled, pending, _ = submit("cancel-before-approval", url)
        _ = ctl.task("p", cancelled.ctx.run_id, "cancel")
        with self.assertRaises(ValueError):
            _ = admin.approval("p", pending)
        cancelled, pending, fingerprint = submit("cancel-after-approval", url)
        _ = admin.approval("p", pending).decide("approve", fingerprint)
        _ = ctl.task("p", cancelled.ctx.run_id, "cancel")
        resume_site_requests(self.db, cfg, "p")
        self.assertEqual(cancelled.status()["status"], "cancelled")
        self.assertIn(
            origin, admin.permissions("p").permissions.browsers["browser:alpha"].origins
        )

        replay_origin = "https://9.9.9.9"
        interrupted, pending, fingerprint = submit(
            "permission-write-interrupted", replay_origin
        )
        _ = admin.approval("p", pending).decide("approve", fingerprint)
        self.assertTrue(
            grant_requested_site(
                settings,
                "p",
                cfg.gui_permissions("p"),
                "browser:alpha",
                replay_origin,
                pending,
            )
        )
        updated = admin.permissions("p")
        _ = admin.permissions(
            "p", PermissionEdit(revision=updated.revision, permissions=empty)
        )
        resume_site_requests(self.db, cfg, "p")
        progress = interrupted.status()
        self.assertEqual((progress["status"], progress["scheduler"]), ("site_access_revoked", "done"))
        self.assertNotIn(
            replay_origin,
            admin.permissions("p").permissions.browsers["browser:alpha"].origins,
        )

        _, full_ref, full_sha = submit("last-site-slot", "https://8.8.4.4")
        sites = tuple(
            f"https://site-{i}.example.org" for i in range(MAX_BROWSER_ORIGINS)
        )

        def set_sites(origins: tuple[str, ...]) -> None:
            _ = admin.permissions(
                "p",
                PermissionEdit(
                    revision=admin.permissions("p").revision,
                    permissions=Permissions(
                        browsers={
                            "browser:alpha": BrowserSites(local=False, origins=origins)
                        },
                        desktops={},
                    ),
                ),
            )

        set_sites(sites)
        decision = ctl.approval("p", full_ref)
        with self.assertRaises(SiteCapacity):
            _ = decision.decide("approve", full_sha)
        self.assertEqual(decision.show()["status"], "WAITING_APPROVAL")
        set_sites(sites[:-1])
        with session_permissions(settings, "p"), self.assertRaises(SitePermissionsBusy):
            _ = decision.decide("approve", full_sha)
        self.assertEqual(decision.decide("approve", full_sha)["status"], "APPROVED")
        self.assertEqual(
            len(admin.permissions("p").permissions.browsers["browser:alpha"].origins),
            MAX_BROWSER_ORIGINS,
        )
        with self.assertRaises(ValueError):
            _ = decision.decide("approve", full_sha)

    def test_only_public_https_origins_can_be_requested(self):
        self.assertTrue(
            allows_navigation(
                "https://EXAMPLE.org:00443/path", ("https://example.org",)
            )
        )
        for url in (
            "http://example.org/",
            "https://127.0.0.1/",
            "https://[::1]/",
            "https://localhost/",
            "https://user:pass@example.org/",
            "file:///etc/hosts",
        ):
            self.assertIsNone(asyncio.run(requestable_origin(url)))
        with patch(
            "tools.browser.server.public_addresses", new=AsyncMock(return_value=[])
        ):
            self.assertIsNone(
                asyncio.run(requestable_origin("https://example.org/private"))
            )
