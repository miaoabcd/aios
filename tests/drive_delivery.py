"""Verified collaboration outputs against a synthetic Google endpoint and real MongoDB."""

import base64
import hashlib
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import TypeAdapter

from core.documents import Document, document, load_document, string_field
from core.google_drive import (
    API,
    FOLDER,
    SCOPE,
    TOKEN,
    UPLOAD,
    Drive,
    DriveError,
    DriveProject,
    OAuthGrant,
    checked,
)
from core.team_policy import TeamRequest, digest
from core.vault_keys import VaultKeys
from tests.team_runtime import CollaborationFixture
from tests.workspace import WorkspaceTest
from tools.google_drive import Arguments, authorize, connect_from
from workers.mcp import StdioTool
from workflows.collaboration import DeliveryAnswer
from workflows.deliverables import (
    Delivery,
    OutputFile,
    final_documents,
    freeze,
    output_folders,
)
from workflows.drive_delivery import article_exports, deliver_next
from workflows.editorial import article_extras
from workflows.verification import RecoveryError
from workflows.workspace_delivery import save_copy


class DocumentTests(WorkspaceTest):
    def test_article_bundle_exports_only_reviewed_passive_attachments(self):
        note = "~~~attachment example.txt\nHello\n~~~"
        body = "# A / B\n~~~attachment ignored.txt\nSkip this\n~~~"
        self.assertEqual(article_extras({"article.md": body, "sources.md": note}), {"example.txt": b"Hello\n"})
        for invalid in ("", note[:-3], note + "\n" + note, note.replace("Hello", " "),
                        note.replace("example", "../etc"), note.replace(".txt", ".py"), note.replace("Hello", "\x00")):
            with self.assertRaises(ValueError):
                _ = article_extras({"sources.md": invalid})
        docs: dict[str, tuple[Path, str]] = {}
        for name, text in (("article.md", body), ("sources.md", note)):
            path = self.root / name
            _ = path.write_text(text)
            docs[name] = path, hashlib.sha256(text.encode()).hexdigest()
        delivery: Document = {"article_bundle": True, "delivery_parent": "Reports", "day": "2026-12-23"}
        exports = article_exports(self.root, set(docs), docs, delivery, self.root)
        self.assertEqual(set(exports), {"A ／ B.md", "A ／ B - 来源.md", "example.txt"})
        project = self.root / "workspace"
        _ = subprocess.run(["git", "init", "-q", str(project)], check=True)
        _ = (project / ".git/info/exclude").write_text("/交付/\n")
        dest = save_copy(project, delivery, "example.txt", *exports["example.txt"])
        self.assertEqual(dest, "交付/Reports/2026-12-23/A ／ B/example.txt")
        self.assertEqual((project / dest).read_bytes(), b"Hello\n")
        delivery["delivery_subfolder"] = "Guides"
        self.assertEqual(article_exports(self.root, set(docs), docs, delivery, self.root), exports)
        self.assertEqual(delivery["delivery_subfolder"], "Guides")
        _ = (self.root / "sources.md").write_text("tampered")
        with self.assertRaises(RecoveryError):
            _ = article_exports(self.root, set(docs), docs, delivery, self.root)

    def test_workspace_copies_are_ignored_independent_and_never_overwrite_edits(self):
        project = self.root / "workspace"
        _ = subprocess.run(["git", "init", "-q", str(project)], check=True)
        original = self.root / "article.md"
        _ = original.write_text("final")
        sha = hashlib.sha256(original.read_bytes()).hexdigest()
        layout: Document = {"day": "2026-12-15", "delivery_subfolder": "Articles"}
        with self.assertRaises(subprocess.CalledProcessError):
            _ = save_copy(project, layout, original.name, original, sha)
        _ = (project / ".git/info/exclude").write_text("/交付/\n")
        dest = project / save_copy(project, layout, original.name, original, sha)
        self.assertEqual(dest, project / "交付/2026-12-15/Articles/article.md")
        self.assertFalse(dest.samefile(original))
        _ = dest.write_text("my changes")
        other = project / save_copy(project, layout, original.name, original, sha)
        self.assertEqual(other, project / save_copy(project, layout, original.name, original, sha))
        self.assertEqual(other.read_text(), "final")
        self.assertEqual(dest.read_text(), "my changes")
        with self.assertRaises(ValueError):
            _ = save_copy(project, layout, "../elsewhere", original, sha)
        with self.assertRaises(ValueError):
            _ = save_copy(project, layout, "wrong.md", original, "0"*64)
        (dest.parent / "退稿").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            _ = save_copy(project, layout, "rejected.md", original, sha, rejected=True)
        self.assertFalse((self.root / "rejected.md").exists())

    def test_post_replacement_checks_previous_version_and_replays_committed_update(self):
        output = self.root / "post.md"
        _ = output.write_text("verified post")
        sha = hashlib.sha256(output.read_bytes()).hexdigest()
        prior: Document = {"name": "old.md", "folder": "rejected", "sha256": "old"}
        meta: Document = {"id": "post", "title": "old.md", "parents": [{"id": "rejected"}],
                          "etag": '"version-1"', "labels": {"trashed": False}, "sha256Checksum": "user-edit"}
        writes: list[str] = []
        def respond(req: httpx.Request) -> httpx.Response:
            if req.method == "PUT":
                self.assertEqual(req.headers["If-Match"], meta["etag"])
                self.assertEqual(req.url.params["removeParents"], "rejected")
                self.assertEqual(req.url.params["addParents"], "day")
                self.assertIn(output.read_bytes(), req.content)
                writes.append(req.method)
                meta.update(title="new.md", parents=[{"id": "day"}], sha256Checksum=sha)
            if "/v3/" in req.url.path:
                return httpx.Response(200, json={"id": "post", "name": "new.md", "parents": ["day"], "trashed": False, "sha256Checksum": sha})
            return httpx.Response(200, json=meta)
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            drive = Drive(client, "fixture")
            with self.assertRaises(DriveError):
                drive.replace_markdown("post", "day", "new.md", output, sha, prior)
            meta["sha256Checksum"] = "old"
            drive.replace_markdown("post", "day", "new.md", output, sha, prior)
            drive.replace_markdown("post", "day", "new.md", output, sha, prior)
        self.assertEqual(writes, ["PUT"])

    def test_report_cannot_be_created_from_an_answer_or_run_summary(self):
        raw = json.dumps({"text": "private chat response", "delivery": {"kind": "report", "documents": []}}).encode()
        _ = (self.root / "report-1.json").write_bytes(raw)
        result: Document = {"status": "completed", "mode": "study", "summary": "private runtime summary", "worker_results": [
            {"delivery_kind": "report", "role": "architect", "task_id": "report-1",
             "hashes": {"report-1.json": hashlib.sha256(raw).hexdigest()}}
        ]}
        with self.assertRaisesRegex(RecoveryError, "standalone project report"):
            _ = final_documents(self.root, result, "report")
        self.assertFalse((self.root / "deliverables").exists())

    def test_native_markdown_filename_is_canonicalized(self):
        file = {"filename": "draft.md", "source": "utf8", "content": "Sample"}
        self.assertEqual(OutputFile.model_validate(file).model_dump(), {"name": "draft.md", "source": "utf8", "content": "Sample"})
        with self.assertRaises(ValueError):
            _ = OutputFile.model_validate({**file, "name": "other.md"})

    def test_draft_echo_does_not_request_workspace_edits(self):
        files = {"draft.md": "Checked draft"}
        reply = DeliveryAnswer(text="finished", files=files, delivery=Delivery(
            kind="files", documents=[OutputFile(name="draft.md", source="utf8", content="Checked draft")],
        ))
        self.assertEqual(reply.separate_documents("engineer").files, files)
        normalized = reply.separate_documents("operator")
        self.assertEqual(normalized.files, {})
        self.assertEqual(normalized.delivery.documents[0].content, "Checked draft")
        for replacements in ({"draft.md": "different"}, {"unrelated.py": "edit"}):
            other = reply.model_copy(update={"files": replacements})
            self.assertEqual(other.separate_documents("operator").files, replacements)

    def test_only_recognized_transient_drive_errors_retry(self):
        for code, reasons, retry in (
            (403, ["userRateLimitExceeded"], True),
            (403, ["rateLimitExceeded"], True),
            (403, ["insufficientFilePermissions"], False),
            (403, ["rateLimitExceeded", "insufficientFilePermissions"], False),
            (403, ["storageQuotaExceeded"], False),
            (403, ["unknown-provider-value"], False),
            (403, [], False),
            (429, [], True),
            (503, [], True),
        ):
            with (
                self.subTest(code=code, reasons=reasons),
                self.assertRaises(DriveError) as caught,
            ):
                _ = checked(
                    httpx.Response(
                        code,
                        json={
                            "error": {
                                "message": "private detail",
                                "errors": [{"reason": r} for r in reasons],
                            }
                        },
                    )
                )
            self.assertEqual(caught.exception.retry, retry)
            self.assertNotIn("private detail", str(caught.exception))
            self.assertNotIn("unknown-provider-value", str(caught.exception))
        with self.assertRaises(DriveError) as malformed:
            _ = checked(httpx.Response(403, content=b"invalid"))
        self.assertFalse(malformed.exception.retry)

    def test_interrupted_upload_resumes_at_confirmed_offset(self):
        size = 8 * 1024 * 1024 + 123
        payload = b"a" * (size - 123) + b"b" * 123
        path = self.root / "report.pdf"
        _ = path.write_bytes(payload)
        sha = hashlib.sha256(payload).hexdigest()
        session = "https://www.googleapis.com/upload/drive/v3/files?upload_id=synthetic"
        ranges: list[str] = []
        creates: list[str] = []
        uploaded = False

        def remote(req: httpx.Request) -> httpx.Response:
            nonlocal uploaded
            if req.method == "GET":
                if uploaded:
                    return httpx.Response(
                        200,
                        json={
                            "id": "known",
                            "name": path.name,
                            "parents": ["folder"],
                            "trashed": False,
                            "sha256Checksum": sha,
                        },
                    )
                return httpx.Response(404)
            if req.method == "POST":
                creates.append(str(req.url))
                return httpx.Response(200, headers={"Location": session})
            self.assertEqual(str(req.url), session)
            ranges.append(req.headers["Content-Range"])
            if len(ranges) == 2:
                raise httpx.ReadTimeout("lost connection", request=req)
            if len(ranges) in (1, 3):
                self.assertEqual(
                    len(req.content), size - 123 if len(ranges) == 1 else 0
                )
                return httpx.Response(308, headers={"Range": f"bytes=0-{size - 124}"})
            self.assertEqual(req.content, b"b" * 123)
            uploaded = True
            return httpx.Response(201)

        state = self.root / "state"
        with (
            patch.dict(os.environ, {"AIOS_STATE_DIR": str(state)}),
            httpx.Client(transport=httpx.MockTransport(remote)) as client,
        ):
            with self.assertRaises(httpx.ReadTimeout):
                Drive(client, "fixture").upload("known", "folder", path.name, path, sha)
            (checkpoint,) = (state / "drive-uploads").iterdir()
            self.assertEqual(checkpoint.stat().st_mode & 0o777, 0o600)
            Drive(client, "fixture").upload("known", "folder", path.name, path, sha)
            self.assertFalse(checkpoint.exists())
        self.assertEqual(len(creates), 1)
        tail = f"bytes {size - 123}-{size - 1}/{size}"
        self.assertEqual(
            ranges, [f"bytes 0-{size - 124}/{size}", tail, f"bytes */{size}", tail]
        )

    def test_private_oauth_callback_requires_only_the_authorization_code(self):
        urls: Queue[str] = Queue()

        def display(message: str, *, flush: bool):
            self.assertTrue(flush)
            urls.put(message.splitlines()[-1])

        with (
            patch("tools.google_drive.print", display),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(authorize, "fixture", 0)
            query = parse_qs(urlsplit(urls.get(timeout=5)).query)
            redirect = query["redirect_uri"][0]
            self.assertEqual(urlsplit(redirect).hostname, "127.0.0.1")
            self.assertEqual(query["scope"], [SCOPE])
            self.assertNotIn("trigger_onepick", query)
            self.assertNotIn("allow_folder_selection", query)
            with httpx.Client(trust_env=False, timeout=5) as client:
                bad = client.get(redirect, params={"state": "wrong", "code": "discard"})
                self.assertEqual(bad.status_code, 400)
                reply = client.get(
                    redirect,
                    params={
                        "state": query["state"][0],
                        "code": "code",
                    },
                )
                self.assertEqual(reply.status_code, 200)
            code, target, verifier = future.result(timeout=5)
            self.assertEqual((code, target), ("code", redirect))
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                .decode()
                .rstrip("=")
            )
            self.assertEqual(query["code_challenge"], [challenge])

    def test_gui_freezes_only_named_originals(self):
        desktop = self.root / "desktops"
        (desktop / "display-77/home").mkdir(parents=True)
        tools = {
            "desktop-77": StdioTool(
                "python",
                ("-m", "tools.computer_use.server", "--root", str(desktop)),
                {},
            ),
            "browser-work": StdioTool("python", ("-m", "tools.browser.server"), {}),
        }
        folders, visible = output_folders(self.root, tools)
        self.assertEqual(visible["browser-work"], "/work")
        self.assertIn(str(folders["browser-work"]), tools["browser-work"].args)
        self.assertEqual(Path(visible["desktop-77"]).name, folders["desktop-77"].name)
        body = b"PK\x03\x04office\xff"
        _ = (folders["desktop-77"] / "成本表.xlsx").write_bytes(body)
        _ = (folders["desktop-77"] / "private-draft.txt").write_text("draft")
        _ = (folders["browser-work"] / "报告.pdf").write_bytes(b"%PDF-1.7\xff")
        files = [
            OutputFile(name="成本表.xlsx", source="desktop-77"),
            OutputFile(name="报告.pdf", source="browser-work"),
        ]
        saved = freeze(
            self.root, "operator-1", Delivery(kind="files", documents=files), folders
        )
        self.assertEqual([p.name for p in saved], [f.name for f in files])
        self.assertEqual(saved[0].read_bytes(), body)
        for name in ("../private-draft.txt", ".secret.txt", "link.pdf", "hard.pdf"):
            with self.subTest(name=name), self.assertRaises((OSError, ValueError)):
                if name == "link.pdf":
                    (folders["browser-work"] / name).symlink_to(saved[0])
                if name == "hard.pdf":
                    os.link(saved[0], folders["browser-work"] / name)
                _ = freeze(
                    self.root,
                    "unsafe",
                    Delivery(
                        kind="files",
                        documents=[OutputFile(name=name, source="browser-work")],
                    ),
                    folders,
                )

    def test_remote_file_with_wrong_parent_or_checksum_is_blocked(self):
        def existing(req: httpx.Request) -> httpx.Response:
            self.assertEqual(req.method, "GET")
            return httpx.Response(
                200,
                json={
                    "id": "known",
                    "name": "file.pdf",
                    "trashed": False,
                    "parents": ["other"],
                    "sha256Checksum": "different",
                },
            )

        with (
            httpx.Client(transport=httpx.MockTransport(existing)) as client,
            self.assertRaises(DriveError),
        ):
            Drive(client, "fixture").upload(
                "known",
                "folder",
                "file.pdf",
                self.root / "file.pdf",
                hashlib.sha256(b"original").hexdigest(),
            )


class DriveWorkflowTests(CollaborationFixture):
    def test_fixed_folder_survives_lost_create_reply_and_project_reconnect(self):
        project = DriveProject(self.db, "p", self.root / "project")
        second = DriveProject(self.db, "other", self.root / "other")
        store = self.root / "keys"
        VaultKeys(store).create(1)
        grant = OAuthGrant(
            client_id="local", client_secret="test", refresh_token="fixture"
        )
        allocated: list[str] = []
        folders: dict[str, Document] = {}
        owner = "owner"

        def network(req: httpx.Request) -> httpx.Response:
            url = str(req.url).split("?")[0]
            if url == TOKEN:
                return httpx.Response(200, json={"access_token": "fixture"})
            if url.endswith("/about"):
                return httpx.Response(200, json={"user": {"permissionId": owner}})
            if url == API + "/generateIds":
                ident = f"folder-{len(allocated)}"
                allocated.append(ident)
                return httpx.Response(200, json={"ids": [ident]})
            if req.method == "POST" and url == API:
                body = load_document(req.content)
                ident = string_field(body, "id")
                if ident in folders:
                    return httpx.Response(409)
                self.assertEqual(body["mimeType"], FOLDER)
                folders[ident] = body
                if len(folders) <= 2 or body["name"] in ("长文", "Reports"):
                    raise httpx.ReadTimeout("folder created, response lost")
                return httpx.Response(201, json={"id": ident})
            self.assertEqual(req.method, "GET")
            body = folders[url.rsplit("/", 1)[-1]]
            return httpx.Response(
                200,
                json={
                    **body,
                    "capabilities": {"canAddChildren": True},
                    "trashed": False,
                },
            )

        with (
            patch("core.google_drive.vault_directory", return_value=store),
            httpx.Client(transport=httpx.MockTransport(network)) as client,
        ):
            drive = Drive(client, "fixture")
            with self.assertRaises(httpx.ReadTimeout):
                _ = project.connect_fixed(drive, grant, 1, "交付成果")
            self.assertIsNone(project.binding())
            root = allocated[0]
            self.assertEqual(
                (folders[root]["name"], folders[root]["parents"]),
                ("交付成果", ["root"]),
            )
            # An existing deployment has the root bound directly to each enrolled project.
            legacy = project.connect(root, grant, 1)
            with self.assertRaises(httpx.ReadTimeout):
                _ = project.connect_fixed(drive, grant, 1, "重试")
            _ = self.db.workflow_runs.insert_one(
                {
                    "_id": "original",
                    "drive_delivery": {
                        "binding": legacy.model_dump(),
                        "state": "pending",
                    },
                    "queue": {"state": "queued"},
                }
            )
            with self.assertRaisesRegex(DriveError, "pending deliveries"):
                _ = project.connect_fixed(drive, grant, 1, "重试")
            self.assertEqual(project.binding(), legacy)
            _ = self.db.workflow_runs.update_one(
                {"_id": "original"},
                {
                    "$set": {
                        "queue.state": "done",
                        "queue.outcome": "completed",
                        "drive_delivery.state": "blocked",
                        "drive_delivery.error": "Google returned HTTP 401",
                    }
                },
            )
            with self.assertRaisesRegex(DriveError, "pending deliveries"):
                _ = project.connect_fixed(drive, grant, 1, "重试")
            self.assertEqual(project.binding(), legacy)
            _ = self.db.workflow_runs.update_one(
                {"_id": "original"}, {"$set": {"drive_delivery.state": "uploaded"}}
            )
            first = project.connect_fixed(drive, grant, 1, "重试")
            connect_from(project, second, client, Arguments(date_timezone="America/Los_Angeles"))
            other = second.binding()
            assert other is not None
            self.assertNotEqual(first.folder, other.folder)
            self.assertEqual(
                (folders[first.folder]["name"], folders[first.folder]["parents"]),
                ("p", [root]),
            )
            self.assertEqual(
                (folders[other.folder]["name"], folders[other.folder]["parents"]),
                ("other", [root]),
            )
            folders[first.folder]["name"] = "Renamed in Drive"
            self.assertEqual(project.connect_fixed(drive, grant, 1, "重连"), first)
            project.disconnect()
            restored = project.connect_fixed(drive, grant, 1, "恢复")
            self.assertEqual(restored.folder, first.folder)
            self.assertNotEqual(restored.connection, first.connection)
            folders[first.folder]["parents"] = ["elsewhere"]
            with self.assertRaisesRegex(DriveError, "moved"):
                _ = project.connect_fixed(drive, grant, 1, "重试")
            owner = "other-owner"
            with self.assertRaisesRegex(DriveError, "Google account"):
                _ = project.connect_fixed(drive, grant, 1, "重试")
            self.assertEqual(project.binding(), restored)
            self.assertEqual(len(allocated), 3)
            self.assertNotIn("day", project.pending_delivery({"_id": "manual"}) or {})
            _ = self.db.team_requests.insert_one({"_id": "manual", "received_at": 3600})
            self.assertEqual((second.pending_delivery({"_id": "manual"}) or {})["day"], "1969-12-31")
            _ = self.db.team_requests.insert_one({"_id": "late", "received_at": 3600, "schedule_day": "1969-12-29"})
            day = string_field(second.pending_delivery({"_id": "late"}) or {}, "day")
            self.assertEqual(day, "1969-12-29")
            ident = second.day_folder(drive, other.folder, day)
            self.assertEqual(ident, second.day_folder(drive, other.folder, day))
            self.assertEqual((folders[ident]["parents"], folders[ident]["name"]), ([other.folder], day))
            with self.assertRaises(httpx.ReadTimeout):
                _ = second.longform_folder(drive, ident)
            articles = second.longform_folder(drive, ident)
            self.assertEqual(articles, second.longform_folder(drive, ident))
            self.assertEqual((folders[articles]["parents"], folders[articles]["name"]), ([ident], "长文"))
            with self.assertRaises(httpx.ReadTimeout):
                _ = second.product_folder(drive, ident, "Reports")
            reports = second.product_folder(drive, ident, "Reports")
            self.assertNotEqual(articles, reports)
            self.assertEqual(reports, second.product_folder(drive, ident, "Reports"))
            self.assertEqual(folders[reports]["parents"], [ident])
            rejected = second.rejected_folder(drive, articles)
            self.assertEqual(folders[rejected]["parents"], [articles])
            another_day = second.day_folder(drive, other.folder, "1970-01-01")
            with self.assertRaises(httpx.ReadTimeout):
                _ = second.longform_folder(drive, another_day)
            self.assertNotEqual(second.longform_folder(drive, another_day), articles)


    def test_delivery_after_completion_and_lost_upload_receipt(self):
        store = self.root / "keys"
        VaultKeys(store).create(1)
        project = DriveProject(self.db, "p", self.root / "project")
        grant = OAuthGrant(
            client_id="local", client_secret="test", refresh_token="fixture"
        )
        metadata: dict[str, Document] = {}
        uploaded: dict[str, bytes] = {}
        allocations: list[str] = []
        writes: list[str] = []
        responses = [
            httpx.Response(
                403, json={"error": {"errors": [{"reason": "rateLimitExceeded"}]}}
            ),
            httpx.Response(
                403,
                json={"error": {"errors": [{"reason": "insufficientFilePermissions"}]}},
            ),
            httpx.Response(401),
        ]
        pdf = b"%PDF-1.7\n\xff\x00\n%%EOF"

        def network(req: httpx.Request) -> httpx.Response:
            url = str(req.url).split("?")[0]
            if url == TOKEN:
                return httpx.Response(200, json={"access_token": "local-token"})
            self.assertEqual(req.headers["Authorization"], "Bearer local-token")
            if url == API + "/generateIds":
                count = int(req.url.params["count"])
                ids = [f"id-{i + len(allocations)}" for i in range(count)]
                allocations.extend(ids)
                return httpx.Response(200, json={"ids": ids})
            if req.method == "GET" and responses:
                return responses.pop(0)
            if req.method == "POST" and url == UPLOAD:
                obj = load_document(req.content)
                ident = string_field(obj, "id")
                self.assertEqual(obj["parents"], ["personal-folder"])
                metadata[ident] = obj
                return httpx.Response(
                    200, headers={"location": UPLOAD + "?upload_id=" + ident}
                )
            if req.method == "PUT":
                ident = req.url.params["upload_id"]
                writes.append(ident)
                uploaded[ident] = req.content
                if len(writes) == 1:
                    raise httpx.ReadTimeout("simulated lost receipt")
                return httpx.Response(200)
            ident = url.rsplit("/", 1)[-1]
            if ident not in uploaded:
                return httpx.Response(404)
            return httpx.Response(
                200,
                json={
                    **metadata[ident],
                    "trashed": False,
                    "sha256Checksum": hashlib.sha256(uploaded[ident]).hexdigest(),
                },
            )

        policy = self.policy()
        team = self.setup_team(policy, "files")
        history = self.setup_team(policy, "prior")
        task = TeamRequest(
            objective="交付 PDF 和 CSV", deliverable_kind="files", mode="single", single_role="researcher"
        )
        _ = history.submit(task, {})
        self.assertNotIn("drive_delivery", history.record())
        answer = {
            "kind": "files",
            "documents": [
                {
                    "name": "最终报告.pdf",
                    "source": "base64",
                    "content": base64.b64encode(pdf).decode(),
                },
                {
                    "name": "数据.csv",
                    "source": "utf8",
                    "content": "日期,总量\n今天,4\n",
                },
            ],
        }
        for exe in (self.root / "bin" / name for name in ("codex", "claude", "agy")):
            fixture = exe.read_text().replace(
                "    answer=json.dumps(answer)",
                "    if 'delivery' in material: answer['delivery']="
                + repr(answer)
                + " if 'PDF' in material['objective'] else {'kind':'report','documents':[],'report_markdown':'# Standalone project report'}\n    answer=json.dumps(answer)",
            )
            _ = exe.write_text(fixture)
        local_client = httpx.Client

        def fixture_client(*, timeout: float) -> httpx.Client:
            return local_client(timeout=timeout, transport=httpx.MockTransport(network))

        with (
            patch("core.google_drive.vault_directory", return_value=store),
            patch(
                "workflows.drive_delivery.httpx.Client",
                side_effect=fixture_client,
            ),
        ):
            _ = project.connect("personal-folder", grant, 1)
            self.assertIsNone(DriveProject(self.db, "p", self.root / "other").binding())
            self.assertNotIn("google_drive", history.submit(task, {}))
            _ = team.submit(task, {})
            self.assertFalse(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(self.dispatch(team), "completed")
            # A dispatcher may already hold the old config when membership changes.
            member = {"_id": digest([self.cfg.principal_id, "p"])}
            _ = self.db.project_assignments.insert_one({**member, "assigned": False})
            self.assertFalse(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual((allocations, writes), ([], []))
            _ = self.db.project_assignments.update_one(
                member, {"$set": {"assigned": True}}
            )
            _ = self.db.workflow_runs.update_one(team.scope, {"$set": {"drive_delivery.product_files": ["draft.md"]}})
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(document(team.status()["google_drive"])["state"], "blocked")
            self.assertEqual((allocations, writes), ([], []))
            _ = self.db.workflow_runs.update_one(team.scope, {"$set": {"drive_delivery.product_files": ["最终报告.pdf", "数据.csv"],
                                                                      "drive_delivery.state": "pending"}})
            for expected in ("retry", "needs_permission", "needs_authorization"):
                self.assertTrue(deliver_next(self.db, self.cfg, "p"))
                self.assertEqual(
                    document(team.status()["google_drive"])["state"], expected
                )
                self.assertFalse(deliver_next(self.db, self.cfg, "p"))
                if expected == "retry":
                    _ = self.db.workflow_runs.update_one(
                        team.scope, {"$set": {"drive_delivery.next": 0}}
                    )
                else:
                    _ = project.connect("personal-folder", grant, 1)
                    self.assertEqual(
                        document(team.status()["google_drive"])["state"], "pending"
                    )
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(document(team.status()["google_drive"])["state"], "retry")
            _ = self.db.workflow_runs.update_one(
                team.scope, {"$set": {"drive_delivery.next": 0}}
            )
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            receipt = document(team.result()["google_drive"])
            self.assertEqual(receipt["state"], "uploaded")
            files = TypeAdapter(list[Document]).validate_python(receipt["files"])
            self.assertEqual([f["name"] for f in files], ["最终报告.pdf", "数据.csv"])
            self.assertEqual(
                uploaded, {"id-0": pdf, "id-1": "日期,总量\n今天,4\n".encode()}
            )
            self.assertEqual(writes, allocations)
            self.assertFalse(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(
                self.db.executions.count_documents({"run_id": team.ctx.run_id}), 1
            )
            report = self.setup_team(policy, "markdown")
            _ = report.submit(
                TeamRequest(objective="请交付纯文字报告", deliverable_kind="report", mode="single"), {}
            )
            self.assertEqual(self.dispatch(report), "completed")
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            md = report.ws.root / "deliverables" / "final" / (report.ctx.run_id + ".md")
            self.assertEqual(md.read_bytes(), uploaded["id-2"])
            self.assertEqual(md.read_text(), "# Standalone project report")
            # A project with Drive enabled still keeps ordinary answers and previously queued
            # pre-policy receipts local. No provider allocation or upload is made.
            chat = self.setup_team(policy, "chat-question")
            _ = chat.submit(TeamRequest(objective="返还原始 JSON。如何上传报告？", mode="single"), {})
            self.assertNotIn("drive_delivery", chat.record())
            self.assertEqual(self.dispatch(chat), "completed")
            active_binding = project.binding()
            assert active_binding is not None
            pending = {"state": "pending", "next": 0, "binding": active_binding.model_dump()}
            _ = self.db.workflow_runs.update_one(chat.scope, {"$set": {"drive_delivery": pending}})
            previous_writes = writes.copy()
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(document(chat.status()["google_drive"])["state"], "no_documents")
            self.assertEqual(writes, previous_writes)
            # A file task cannot fall back to uploading the worker's chat text as Markdown.
            _ = self.db.workflow_runs.update_one(report.scope, {"$set": {"drive_delivery": pending, "team_request.deliverable_kind": "files"}})
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(document(report.status()["google_drive"])["state"], "blocked")
            self.assertEqual(writes, previous_writes)

            another = self.setup_team(policy, "destination-changed")
            _ = another.submit(task, {})
            self.assertEqual(self.dispatch(another), "completed")
            _ = project.connect("another-folder", grant, 1)
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(
                document(another.status()["google_drive"])["state"], "disconnected"
            )
            self.assertEqual(len(writes), 3)
            project.disconnect()
            self.assertNotIn("fixture", json.dumps(another.status()))
