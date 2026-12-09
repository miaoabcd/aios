"""Reviewed publication handoffs, repair, and the exact Drive-ready originals."""

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

from PIL import Image
from pydantic import SecretStr

from core.agent_registry import Registry
from core.documents import Document, document, load_document, string_field
from core.google_drive import Drive, DriveError, DriveProject, OAuthGrant
from core.project_products import EditorialTeam, ProjectProduct
from core.project_workers import ProjectWorkers
from core.team_policy import Agent, TeamRequest
from core.tool_receipts import record
from tests.team_runtime import CollaborationFixture
from tools.telegram_text import readable
from workers._process import CommandOutput
from workers.mcp import StdioTool
from workers.reply import WorkerReply
from workflows.collaboration import Collaboration
from workflows.deliverables import final_documents
from workflows.drive_delivery import deliver_next
from workflows.editorial import Series, verify_series
from workflows.verification import RecoveryError

URL = "https://example.org/series"
SERIES = {
    "title": "Participation by year",
    "unit": "people",
    "source_url": URL,
    "points": [{"label": "2024", "value": 20}, {"label": "2025", "value": 45}],
}
SHAPE = {
    "kind": "line",
    "color": "accent",
    "points": [{"x": 10, "y": 10}, {"x": 70, "y": 53}],
}


class EditorialRuntimeTests(CollaborationFixture):
    def run_edition(
        self,
        *,
        long: bool,
        charts: bool = False,
        passes: bool = True,
        scheduled: bool = False,
        archive_rejected: bool = False,
        per_post: bool = False,
    ) -> Collaboration:
        raw = self.cfg.model_dump(mode="json")
        raw["project_tools"] = {
            "p": {
                "browser:alpha": {
                    "root": str(self.root / "profiles"),
                    "chrome": "/usr/bin/chromium",
                    "origin": "https://example.org",
                }
            }
        }
        _ = (self.root / "controller.json").write_text(json.dumps(raw))
        policy = self.policy()
        policy.agents["claude-2"] = policy.agents["claude"].model_copy(
            update={"home": self.root / "art"}
        )
        (self.root / "art").mkdir()
        member = EditorialTeam(
            writer="claude",
            fact_checker="codex",
            designer="claude-2" if long else None,
            archive_rejected=archive_rejected, review_each_post=per_post,
        )
        product = ProjectProduct(
            names=("article",),
            instructions="Write one post",
            files=("one.md", "two.md", "sources.md") if per_post else ("article.md", "sources.md"),
            schedule_files=() if per_post else ("article.md", "sources.md"),
            browser="browser:alpha",
            editorial=member,
        )
        team = Collaboration(self.db, self.cfg.context("p", "edition"), policy)
        key = ProjectWorkers.key("p", team.ctx.project)
        _ = self.db.project_briefs.insert_one(
            {"_id": key, "products": [product.model_dump(mode="json")]}
        )
        _ = self.db.drive_projects.insert_one(
            {
                "_id": key,
                "connection": "fixture",
                "folder": "edition",
                "date_timezone": "UTC",
            }
        )
        original = TeamRequest(objective="write an article", deliverable_kind="files")
        if scheduled:
            req = team.intent(
                original,
                schedule_workspace=key,
                schedule_day="2026-12-10",
                schedule_product="article",
            )
        else:
            req = team.intent(original)
        self.assertEqual(team.intent(original), req)
        self.assertEqual(req.mode, "editorial")
        stages: list[str] = []

        def turn(
            agent: Agent,
            prompt: str,
            _cwd: Path,
            logs: Path,
            _path: str,
            _timeout: float,
            _model: str | None,
            tools: Mapping[str, StdioTool],
            **_options: object,
        ) -> WorkerReply:
            material = load_document(prompt)
            stage = string_field(material, "stage")
            stages.append(stage)
            inputs = cast(list[Document], material["verified_inputs"])
            answer: Document = {"text": stage, "verdict": "pass"}
            previous = {string_field(i, "stage"): i for i in inputs}
            for tool in tools.values():
                audit = Path(tool.args[tool.args.index("--audit-file") + 1])
                record(audit, "browser_navigate", URL.encode())
                record(audit, "browser_snapshot", stage.encode())
            if per_post and stage.startswith("draft-"):
                names = cast(list[str], material["required_files_this_turn"])
                self.assertEqual(names, ["one.md", "two.md", "sources.md"] if stage == "draft-1" else ["two.md", "sources.md"])
                answer["delivery"] = {"kind": "files", "documents": [
                    {"name": n, "source": "utf8", "content": URL if n == "sources.md" else n + stage} for n in names]}
            elif stage.startswith("fact-check-posts-"):
                draft = "draft-" + stage.split("-")[-1]
                originals = document(previous[draft]["draft_documents"])
                verdict = "pass" if stage == "fact-check-posts-3" else "revise"
                answer.update(verdict=verdict, posts=[{"filename": n, "title": n.split(".")[0], "sources": URL,
                              "verdict": "pass" if n == "one.md" else verdict, "reason": "Check the date."}
                             for n in originals if n != "sources.md"])
            elif stage.startswith("draft-"):
                self.assertEqual(agent.home, policy.agents["claude"].home)
                self.assertEqual(len(tools), 1)
                if stage == "draft-2":
                    self.assertIn("fact-check-1", previous)
                    self.assertIn("draft-1", previous)
                answer["delivery"] = {
                    "kind": "files",
                    "documents": [
                        {
                            "name": "article.md",
                            "source": "utf8",
                            "content": "# Two surveys\n" + stage,
                        },
                        {"name": "sources.md", "source": "utf8", "content": URL},
                    ],
                }
            elif stage.startswith("fact-check-"):
                self.assertEqual(agent.engine, "codex")
                self.assertEqual(len(tools), 1)
                draft = "draft-" + stage[-1]
                self.assertEqual(
                    document(previous[draft]["draft_documents"])["article.md"],
                    "# Two surveys\n" + draft,
                )
                answer["verdict"] = (
                    "pass" if passes and stage == "fact-check-2" else "revise"
                )
                if answer["verdict"] == "revise":
                    answer["text"] = (
                        "Source table and draft disagree. Check sample size for "
                        + stage
                    )
                if charts and answer["verdict"] == "pass":
                    answer["charts"] = [SERIES]
            else:
                self.assertEqual(agent.home, policy.agents["claude-2"].home)
                self.assertFalse(tools)
                self.assertEqual(set(previous), {"draft-2", "fact-check-2"})
                answer["art"] = {
                    "palette": "forest",
                    "composition": "art-left",
                    "shapes": [SHAPE] * 3,
                    "chart_styles": ["bar"] if charts else [],
                }
            logs.mkdir(exist_ok=True, parents=True)
            output = logs / (stage + "-output")
            _ = output.write_text(json.dumps(answer))
            return WorkerReply(
                CommandOutput(0, output, output), "completed", output.read_text()
            )

        with (
            patch.object(Registry, "verified", return_value=True),
            patch.object(Registry, "resource_verified", return_value=True),
            patch("workflows.collaboration.run_turn", side_effect=turn),
        ):
            _ = team.submit(req, self.cfg.tool_servers()["p"])
            self.assertEqual(self.dispatch(team), "completed" if passes or per_post else "changes_required")
            if per_post:
                first = team.result()
                self.assertIn("1/2 篇通过", readable("/result", first))
                with (
                    patch.object(DriveProject, "vault", return_value=Mock(**{"for_handler.return_value": SecretStr(
                        '{"client_id":"fixture","client_secret":"test","refresh_token":"test"}')})),
                    patch.object(OAuthGrant, "access", return_value="test"),
                    patch.object(DriveProject, "day_folder", return_value="day"),
                    patch.object(DriveProject, "rejected_folder", return_value="rejected"),
                    patch.object(Drive, "allocate", return_value=["a", "b", "notes"]),
                    patch.object(Drive, "upload") as upload,
                ):
                    self.assertTrue(deliver_next(self.db, self.cfg, "p"))
                    self.assertEqual([c.args[:3] for c in upload.call_args_list], [
                        ("a", "day", "01-one.md"), ("b", "rejected", "审核失败-02-two.md"), ("notes", "day", "热点与来源.md")])
                team.retry_post("02", "request-a")
                team.retry_post("02", "request-a")
                self.assertEqual(self.dispatch(team), "completed")
                with (
                    patch.object(DriveProject, "vault", return_value=Mock(**{"for_handler.return_value": SecretStr(
                        '{"client_id":"fixture","client_secret":"test","refresh_token":"test"}')})),
                    patch.object(OAuthGrant, "access", return_value="test"),
                    patch.object(DriveProject, "day_folder", return_value="day"),
                    patch.object(Drive, "upload") as new_file,
                    patch.object(Drive, "replace_markdown") as replace,
                ):
                    self.assertTrue(deliver_next(self.db, self.cfg, "p"))
                    new_file.assert_not_called()
                    self.assertEqual([c.args[:3] for c in replace.call_args_list],
                                     [("b", "day", "02-two.md"), ("notes", "day", "热点与来源.md")])
                final = team.result()
                self.assertIn("2/2 篇通过", readable("/result", final))
                self.assertEqual([p["draft"] for p in cast(list[Document], final["post_reviews"])], ["draft-1", "draft-3"])
                self.assertEqual(stages, ["draft-1", "fact-check-posts-1", "draft-2", "fact-check-posts-2", "draft-3", "fact-check-posts-3"])
                return team
        self.assertEqual(
            stages,
            ["draft-1", "fact-check-1", "draft-2", "fact-check-2"]
            + (["artwork-2"] if long and passes else []),
        )
        return team

    def test_scheduled_posts_pin_approved_versions_and_retry_only_one_rejection(self):
        _ = self.run_edition(long=False, scheduled=True, archive_rejected=True, per_post=True)

    def test_short_posts_require_independent_approval(self):
        team = self.run_edition(long=False)
        files = final_documents(team.ws.root, team.result(), "files")
        self.assertEqual(set(files), {"article.md", "sources.md"})
        self.assertIn("draft-2", files["article.md"][0].read_text())

    def test_rejected_article_has_no_final_delivery_or_art(self):
        team = self.run_edition(long=True, passes=False)
        self.assertFalse(deliver_next(self.db, self.cfg, "p"))
        with self.assertRaises(RecoveryError):
            _ = final_documents(team.ws.root, team.result(), "files")

    def test_rejected_scheduled_article_retries_marked_copies_with_same_drive_ids(self):
        team = self.run_edition(
            long=True, passes=False, scheduled=True, archive_rejected=True
        )
        status = team.result()
        self.assertEqual(document(status["google_drive"])["state"], "pending")
        self.assertIn("Source table and draft disagree", readable("/result", status))
        remote: dict[str, tuple[str, bytes, str]] = {}
        writes: list[str] = []

        def store(ident: str, folder: str, name: str, path: Path, sha: str) -> None:
            self.assertEqual(folder, "date-folder")
            content = path.read_bytes()
            self.assertTrue(content.startswith("# 审核失败".encode()))
            self.assertIn(
                b"Source table and draft disagree. Check sample size for fact-check-2",
                content,
            )
            self.assertNotIn(b"fact-check-1", content)
            self.assertEqual(sha, hashlib.sha256(content).hexdigest())
            item = name, content, sha
            self.assertEqual(remote.setdefault(ident, item), item)
            writes.append(ident)
            if len(writes) == 1:
                raise DriveError("Interrupted upload response", retry=True)

        with (
            patch.object(
                DriveProject,
                "vault",
                return_value=Mock(
                    **{
                        "for_handler.return_value": SecretStr(
                            '{"client_id":"fixture","client_secret":"fixture","refresh_token":"fixture"}'
                        )
                    }
                ),
            ),
            patch.object(OAuthGrant, "access", return_value="token"),
            patch.object(
                DriveProject, "day_folder", return_value="date-folder"
            ) as folder,
            patch.object(
                Drive, "allocate", return_value=["remote-1", "remote-2"]
            ) as allocate,
            patch.object(Drive, "upload", side_effect=store),
        ):
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(document(team.status()["google_drive"])["state"], "retry")
            _ = self.db.workflow_runs.update_one(
                team.scope, {"$set": {"drive_delivery.next": 0}}
            )
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertFalse(deliver_next(self.db, self.cfg, "p"))
            allocate.assert_called_once_with(2)
            self.assertEqual(folder.call_args.args[-1], "2026-12-10")
        originals = {name: content for name, content, _ in remote.values()}
        self.assertEqual(set(originals), {"审核失败-article.md", "审核失败-sources.md"})
        self.assertTrue(
            originals["审核失败-article.md"].endswith(b"# Two surveys\ndraft-2")
        )
        self.assertTrue(originals["审核失败-sources.md"].endswith(URL.encode()))
        self.assertEqual(len(remote), 2)
        self.assertEqual(team.result()["status"], "changes_required")
        self.assertIn("退稿已归档到 Google Drive", readable("/result", team.result()))

    def test_rejected_manual_short_blocks_if_reviewed_text_changes(self):
        team = self.run_edition(long=False, passes=False, archive_rejected=True)
        _ = (team.ws.root / "deliverables/draft-2/article.md").write_text("replaced")
        with patch("workflows.drive_delivery.transfer") as send:
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            send.assert_not_called()
        self.assertEqual(document(team.record()["drive_delivery"])["state"], "blocked")

    def test_chart_and_cover_are_bound_to_approved_draft(self):
        team = self.run_edition(long=True, charts=True, scheduled=True)
        files = final_documents(team.ws.root, team.result(), "files")
        self.assertEqual(
            set(files),
            {"article.md", "sources.md", "article-cover.png", "article-chart-1.png"},
        )
        with Image.open(files["article-cover.png"][0]) as cover:
            self.assertEqual(cover.size, (1600, 640))
        with Image.open(files["article-chart-1.png"][0]) as chart:
            self.assertEqual(chart.size, (1600, 900))
            self.assertEqual(chart.info["Source"], URL)
        with patch(
            "workflows.drive_delivery.transfer",
            return_value=[{"name": n} for n in files],
        ) as upload:
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            upload.assert_called_once()
        delivery = document(team.record()["drive_delivery"])
        self.assertEqual(delivery["day"], "2026-12-10")
        self.assertEqual(delivery["state"], "uploaded")
        self.assertEqual(upload.call_args.args[-1], files)
        _ = files["article-chart-1.png"][0].write_bytes(b"replaced")
        with self.assertRaises(RecoveryError):
            _ = team.result()
        with self.assertRaises(RecoveryError):
            verify_series(
                [Series.model_validate(SERIES)],
                {"sources.md": "https://example.org/other"},
            )

    def test_long_article_with_no_comparable_data_gets_only_a_cover(self):
        team = self.run_edition(long=True)
        self.assertEqual(
            set(final_documents(team.ws.root, team.result(), "files")),
            {"article.md", "sources.md", "article-cover.png"},
        )
