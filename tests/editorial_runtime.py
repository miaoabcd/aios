"""Reviewed publication handoffs, repair, and the exact Drive-ready originals."""

import hashlib
import json
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image
from playwright.sync_api import sync_playwright
from pydantic import SecretStr

from core.agent_registry import Registry
from core.cancellation import cancellation_check
from core.documents import Document, document, load_document, string_field
from core.google_drive import Drive, DriveError, DriveProject, OAuthGrant
from core.project_permissions import PermissionEdit, project_permissions
from core.project_products import (
    EditorialTeam,
    PostResearch,
    ProjectProduct,
    RequiredPolish,
)
from core.project_skills import Package, ProjectSkills, active_skills
from core.project_workers import ProjectWorkers
from core.team_policy import Agent, TeamRequest
from core.tool_receipts import record
from tests.gui import chrome_executable
from tests.team_runtime import CollaborationFixture
from tools.telegram_text import readable
from workers._process import CommandOutput
from workers.mcp import StdioTool
from workers.reply import WorkerReply
from workflows.collaboration import Collaboration
from workflows.deliverables import final_documents
from workflows.drive_delivery import deliver_next
from workflows.editorial import Series, article_filenames, verify_series
from workflows.illustrated import layout
from workflows.publish_html import render_publish_html
from workflows.scheduling import Scheduler
from workflows.verification import RecoveryError
from workflows.x_posts import source_issue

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


class LinkedPostTests(TestCase):
    def test_previous_edition_link_cannot_pass_even_after_a_clean_browser_review(self):
        from core.research_reader import PostHistory
        from workflows.x_posts import enforce_sources

        history = PostHistory([{"day":"2027-01-01","event":"Launch","source":URL,"link":URL+"/final"}])
        again = URL+"/final?utm_source=mirror"
        fresh = URL+"/update"
        posts = [{"filename":name,"sources":link,"verdict":"pass"} for name,link in (("a",again),("b",fresh))]
        result = enforce_sources({"verdict":"pass","posts":posts},{"a":"Old\n\n"+again,"b":"New\n\n"+fresh},
                                 250,verified={again,fresh},history=history)
        self.assertEqual(result["verdict"],"revise")
        old, new = cast(list[Document], result["posts"])
        self.assertEqual((old["verdict"],old["repair"],new["verdict"]),("revise","author","pass"))

    def test_missing_body_does_not_discard_verified_overflow(self):
        from workflows.x_posts import PartialPosts

        slots = [str(i) for i in range(11)]
        partial = PartialPosts(slots=slots, events=[{"event": n} for n in slots],
                               bodies=dict.fromkeys(slots[:10], "ready"), notes="", minimum=10)
        self.assertEqual(partial.retained_events(), partial.events)
        self.assertEqual(partial.missing(), ["10"])


    def test_only_per_post_review_can_add_a_source_index_to_ten_files(self):
        posts = tuple(f"post-{i:02}.md" for i in range(1, 11))
        team = EditorialTeam(writer="writer", fact_checker="checker", review_each_post=True)
        linked = ProjectProduct(names=("batch",), instructions="Write", browser="browser:alpha",
                                editorial=team, files=(*posts, "sources.md"))
        self.assertEqual(len(linked.files), 11)
        with self.assertRaises(ValueError):
            _ = ProjectProduct(names=("batch",), instructions="Write", files=linked.files)
        for files in ((*posts, "extra.md"), (*posts, "extra.md", "sources.md")):
            with self.subTest(files=files), self.assertRaises(ValueError):
                _ = ProjectProduct(names=("batch",), instructions="Write", files=files,
                                   browser="browser:alpha", editorial=team)

    def test_weighted_body_and_single_verified_source(self):
        link = URL + "?id=" + "x" * 320
        note = f"[Original]({link}) and {URL}/other"
        for body in ("a" * 250, "汉" * 125, "👩‍💻" * 125, "e\u0301" * 250):
            with self.subTest(body=body[:5]):
                self.assertIsNone(source_issue(body + "\r\n\r\n" + link + "\n", note, 250))
                self.assertIsNotNone(source_issue(body + "a\n\n" + link, note, 250))

    def test_rejects_missing_extra_unmatched_and_malformed_links(self):
        for text in ("Body", "Body\n" + URL, "Body\n\n[Source](" + URL + ")",
                     "Body\n\n" + URL + ".", "Body\n\n" + URL + "\nMore",
                     "Body " + URL + "\n\n" + URL, "\n\n" + URL,
                     "Body\n\nhttps://127.0.0.1/x", "Body\n\nhttp://example.org/series"):
            with self.subTest(text=text):
                self.assertIsNotNone(source_issue(text, text, 250))
        self.assertIsNotNone(source_issue("Body\n\n" + URL, URL + "-other", 250))
        with self.assertRaises(ValueError):
            _ = EditorialTeam(writer="writer", fact_checker="checker", post_format="x_with_source", post_character_limit=250)
        for limit in (None, 256):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                _ = EditorialTeam(writer="writer", fact_checker="checker", review_each_post=True,
                                  post_format="x_with_source", post_character_limit=limit)

    def test_linked_post_needs_a_report_not_a_search_or_homepage(self):
        base = "https://paper.example.org/"
        for path in ("", "?utm_source=share", "news", "news/uk", "news/search?q=topic", "search/results?q=topic",
                     "business/", "category/technology", "index.html"):
            with self.subTest(path=path):
                self.assertIsNotNone(source_issue("Body\n\n"+base+path,base+path,250))
        for path in ("?p=234", "news/uk/articles/151", "tech/first-flight", "search-engine-launch", "item?id=432"):
            with self.subTest(path=path):
                self.assertIsNone(source_issue("Body\n\n"+base+path,base+path,250))


class IllustratedLayoutTests(TestCase):
    def test_offline_publishing_copy_and_markdown_follow_reading_order(self):
        texts = {
            "story.md": (
                "# Title & test\n\n## A heading\n\n[Survey](" + URL + ")\n\nA total of 20 rose to 45.\n\n"
                + "Another **comparison**.\n\nConclusion <script>bad()</script> ![remote](https://example.org/x)"
            ),
            "sources.md": "Private appendix " + URL,
        }
        first = Series.model_validate(SERIES)
        second = first.model_copy(update={"title": "B & C", "after_text": "Another **comparison**"})
        with TemporaryDirectory() as root, sync_playwright() as pw:
            images = [Path(root) / ("story-" + name + ".png") for name in ("cover", "chart-1", "chart-2")]
            for path in images:
                Image.new("RGB", (8, 8)).save(path)
            output = render_publish_html(texts, images, [second, first])
            browser = pw.chromium.launch(executable_path=chrome_executable())
            page = browser.new_page(offline=True, permissions=["clipboard-read", "clipboard-write"])
            page.set_default_timeout(5000)
            _ = page.goto(output.as_uri())
            self.assertEqual(page.locator("script").count(), 1)
            self.assertEqual(page.locator("img").count(), 3)
            self.assertEqual(page.locator("figure .asset").first.get_attribute("download"), "story-chart-2.png")
            page.locator('[data-copy="all"]').click()
            page.locator("output").filter(has_text="已复制正文").wait_for()
            copied = cast(str, page.evaluate('navigator.clipboard.readText()'))
            self.assertLess(copied.index("rose to 45"), copied.index("Participation by year"))
            self.assertLess(copied.index("Participation by year"), copied.index("Another comparison"))
            self.assertLess(copied.index("B & C"), copied.index("Conclusion"))
            for label in ("Title & test", "Private appendix", "复制", "下载"):
                self.assertNotIn(label, copied)
            with page.expect_download() as marked:
                page.locator(".export").click()
            content = marked.value.path().read_text()
            self.assertLess(content.index("rose to 45"), content.index("story-chart-2.png"))
            self.assertLess(content.index("story-chart-2.png"), content.index("Another **comparison**"))
            self.assertLess(content.index("story-chart-1.png"), content.index("Conclusion"))
            browser.close()

    def test_placement_caption_and_sources_use_only_approved_inputs(self):
        texts = {
            "story.md": (
                "# Heading\n\n[Survey](" + URL + ")\n\nA total of 20 rose to 45.\n\n"
                + "The second comparison.\n\nConclusion <script>bad()</script> ![remote](https://example.org/x)"
            ),
            "sources.md": "Study " + URL,
        }
        first = Series.model_validate(SERIES)
        second = first.model_copy(update={"title": "B & C", "after_text": "second comparison"})
        with TemporaryDirectory() as root:
            images = [Path(root) / ("story-" + name + ".png") for name in ("cover", "chart-1", "chart-2")]
            for path in images:
                _ = path.write_bytes(b"image")
            html = layout(texts, images, [second, first])
            with self.assertRaises(RecoveryError):
                _ = layout(texts, images[::-1], [second, first])
        self.assertEqual(html.count("<img "), 3)
        self.assertEqual(html.count("<figure>"), 2)
        self.assertEqual(html.count('href="' + URL + '"'), 3)
        self.assertNotIn("<script>", html)
        sequence = ["rose to 45", "Participation by year · people", "second comparison",
                    "B &amp; C · people", "Conclusion", "<section>", "Study "]
        offsets = [html.index(s) for s in sequence]
        self.assertEqual(offsets, sorted(offsets))

    def test_pdf_requires_designer_and_is_opt_in(self):
        with self.assertRaises(ValueError):
            _ = EditorialTeam(writer="writer", fact_checker="checker", illustrated_pdf=True)
        team = EditorialTeam(writer="writer", fact_checker="checker", designer="artist")
        self.assertNotIn("illustrated_pdf", team.model_dump())
        self.assertNotIn("publish_html", team.model_dump())
        with self.assertRaises(ValueError):
            _ = EditorialTeam(writer="writer", fact_checker="checker", publish_html=True)


class EditorialRuntimeTests(CollaborationFixture):
    def test_post_history_is_bounded_and_uses_only_same_schedule_public_deliveries(self):
        from workflows.x_posts import delivered_post_history

        prefix = "daily-"+"a"*32+"-"
        ctx = self.cfg.context("p",prefix+"2027-01-02")
        content = ("Original\n\n"+URL+"/final").encode()
        _ = (ctx.project/"post.md").write_bytes(content)
        for day in ("2026-12-25","2026-12-26","2026-12-27","2026-12-28","2026-12-29","2026-12-30",
                    "2026-12-31","2027-01-01","2027-01-02"):
            request = prefix+day if day!="2026-12-31" else prefix.replace("a"*32,"b"*32)+day
            past = self.cfg.context("p",request)
            binding = past.model_dump(mode="json")
            if day=="2026-12-29":
                binding["project"] = str(self.root/"other")
            _ = self.db.team_requests.insert_one({"_id":past.run_id,"schedule_day":day,
                "project_product":"news","project_id":"p","principal_id":ctx.principal_id,"request_id":request})
            _ = self.db.workflow_runs.insert_one({"_id":past.run_id,"project_id":"p","kind":"team",
                "principal_id":ctx.principal_id,"request_id":request,"queue_binding":binding,
                "team_request":{"data_class":"internal" if day=="2026-12-28" else "public"},
                "queue":{"state":"done","outcome":"completed"},
                "selected_posts":{"events":[{"event":day,"source":URL+"/"+day,"signal_url":URL+"/rank"},
                                            {"event":"Rejected","source":URL+"/rejected"}]},
                "drive_delivery":{"state":"pending" if day=="2026-12-27" else "uploaded","day":day,
                    "review_each_post":True,"workspace_files":["post.md"],"files":[
                        {"slot":"01","folder":"approved","name":"post.md","sha256":hashlib.sha256(content).hexdigest()},
                        {"slot":"02","folder":"rejected","name":"rejected.md"},
                        {"slot":"sources","folder":"approved","name":"sources.md"}]}})
        history = delivered_post_history(self.db,ctx)
        self.assertCountEqual([e["event"] for e in history],["2027-01-01","2026-12-30","2026-12-26"])
        self.assertTrue(all(e["link"]==URL+"/final" for e in history))
        self.assertTrue(all(not e.get("signal_url") for e in history))
        _ = (ctx.project/"post.md").write_text("Edited\n\n"+URL+"/untrusted")
        self.assertNotIn("untrusted",str(delivered_post_history(self.db,ctx)))
        self.assertEqual(delivered_post_history(self.db,self.cfg.context("p","ordinary")),[])

    def run_edition(
        self,
        *,
        long: bool,
        charts: bool = False,
        passes: bool = True,
        scheduled: bool = False,
        archive_rejected: bool = False,
        per_post: bool = False,
        serial: bool = False,
        review_rounds: int | None = None,
        workspace_ceiling: int | None = None,
        pass_at: int = 2,
        scoped_skills: bool = False,
        gap_at_start: bool = False,
        separate_folder: bool = False,
        by_title: bool = False,
        subfolder: str | None = None,
        bundle: bool = False,
        illustrated: bool = False,
        publish_html: bool = False,
        linked: bool = False,
        polish: str = "",
        expire_checks: bool = False,
        scout: bool = False,
        signals: bool = False,
        resume_research: bool = False,
        overflow: int = 0,
        interruption: str = "",
        neon: bool = False,
    ) -> Collaboration:
        raw = self.cfg.model_dump(mode="json")
        raw["project_tools"] = {
            "p": {
                "browser:alpha": {
                    "root": str(self.root / "profiles"),
                    "chrome": "/usr/bin/chromium",
                    "origin": "https://example.org",
                    "schedule_probe": {"origin": "https://example.org", "title": "Example"},
                }
            }
        }
        _ = (self.root / "controller.json").write_text(json.dumps(raw))
        if interruption or neon:
            defaults = self.cfg.gui_permissions("p")
            current = project_permissions(self.cfg.resource_root, "p", defaults, None)
            current.permissions.browsers["browser:alpha"] = defaults.browsers["browser:alpha"].model_copy(
                update={"public_web": True})
            _ = project_permissions(self.cfg.resource_root, "p", defaults,
                                    PermissionEdit(revision=current.revision, permissions=current.permissions))
        policy = self.policy()
        policy.agents["claude-2"] = policy.agents["claude"].model_copy(
            update={"home": self.root / "art"}
        )
        (self.root / "art").mkdir()
        posts: tuple[str, ...] = ("one.md", "two.md", "three.md", "four.md", "five.md")
        if scout:
            posts += ("six.md", "seven.md", "eight.md", "nine.md", "ten.md")
        writing_skills = ("trends",) if polish and per_post else ("openings",) if polish else ("polish", "openings") if long else ("polish",)
        art_skills = ("visuals",) if long and polish else ()
        package = Package.read(b"---\nname: copyedit\ndescription: Revise\n---\nEdit prose.", archive=False)
        route = polish == "route"
        strict = polish in {"rewrite", "unchanged", "retry_rewrite", "route", "wording"}
        if strict:
            home = self.root / "editor"
            home.mkdir()
            policy.agents["editor"] = policy.agents["claude"].model_copy(update={"home": home, "roles": frozenset({"reviewer"})})
        required = RequiredPolish.model_validate({"skill": package.name, "sha256": package.checksum(),
            **({"route_revisions":True} if route or polish == "wording" else {}),
            **({"rewrite_worker": "editor"} if strict else {})}) if polish else None
        member = EditorialTeam(
            writer="claude", language="Italian",
            post_research=PostResearch.model_validate({"worker":"reader","skills":["trends"],
                **({"feed_minimum":2} if signals else {}), **({"include_all":True} if overflow else {})}) if scout else None,
            stage_instructions={"architect": "Use field journal artwork."},
            post_character_limit=250 if linked else 500 if per_post else None,
            post_format="x_with_source" if linked else None,
            source_index_name="References.md" if per_post else None,
            separate_longform_folder=separate_folder,
            article_title_filenames=by_title,
            article_bundle=bundle,
            illustrated_pdf=illustrated,
            publish_html=publish_html,
            required_polish=required,
            fact_checker="gemini" if neon else "codex",
            designer="claude-2" if long else None,
            archive_rejected=archive_rejected, review_each_post=per_post, review_rounds=review_rounds,
            stage_skills={"operator": writing_skills, "researcher": ("originality",), "architect": art_skills} if scoped_skills else None,
        )
        product = ProjectProduct(
            names=("article",),
            workspace_copy=by_title or bool(polish and per_post),
            delivery_parent="Features" if by_title else None,
            delivery_subfolder=subfolder,
            instructions="Write one post",
            files=(*posts, "sources.md") if per_post else ("article.md", "sources.md"),
            schedule_files=() if per_post else ("article.md", "sources.md"),
            browser="browser:alpha",
            editorial=member,
        )
        team = Collaboration(self.db, self.cfg.context("p", "edition"), policy)
        if product.workspace_copy:
            _ = subprocess.run(["git", "init", "-q", str(team.ctx.project)], check=True)
            _ = (team.ctx.project / ".git/info/exclude").write_text("/交付/\n")
        if polish and polish != "missing":
            library = ProjectSkills("p", team.ctx.project, team.ctx.artifact_root)
            if polish == "wrong":
                package.files["SKILL.md"] += b" Different revision."
            _ = library.install(package, "tester")
        if scoped_skills:
            library = ProjectSkills("p", team.ctx.project, team.ctx.artifact_root)
            for skill in ("polish", "openings", "originality", "unassigned", "trends", "visuals"):
                guide = f"---\nname: {skill}\ndescription: Check {skill}\n---\nInstructions for {skill}."
                files = {"SKILL.md": guide.encode(), "references/note.txt": skill.encode()}
                if skill == "openings":
                    files["references/samples.md"] = b"[Comparison](https://example.org/example-essay)"
                _ = library.install(Package.from_files(files), "tester")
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
        episode: Document = {"key": key, "number": 2, "selected": {"title": "Second idea", "subject": "Surveys", "angle": "Compare"},
                             "previous": [{"number": 1, "title": "First article"}]}
        if serial:
            _ = self.db.editorial_ballots.insert_one({"workspace": key, "state": "selected", "owner": team.ctx.principal_id,
                "day": "2026-12-10", "episode": episode, "run_id": team.ctx.run_id, "project": "p"})
        original = TeamRequest(objective="write an article", deliverable_kind="files")
        limits = {key: workspace_ceiling} if workspace_ceiling is not None else {}
        if scheduled:
            req = team.intent(
                original,
                schedule_workspace=key,
                schedule_day="2026-12-10",
                schedule_product="article",
                article_review_limits=limits,
            )
        else:
            req = team.intent(original, article_review_limits=limits)
        if separate_folder:
            _ = self.db.project_briefs.update_one({"_id": key}, {"$unset": {"products.0.editorial.separate_longform_folder": ""}})
        if by_title and not bundle:
            _ = self.db.project_briefs.update_one({"_id": key}, {"$unset": {"products.0.delivery_parent": "", "products.0.editorial.article_title_filenames": ""}})
        if scoped_skills:
            _ = self.db.project_briefs.update_one({"_id": key}, {"$set": {"products.0.editorial.stage_skills": {"architect": ["unassigned"]}}})
        if polish:
            _ = self.db.project_briefs.update_one({"_id": key}, {"$unset": {"products.0.editorial.required_polish": ""}})
        effective_rounds = req.rounds if review_rounds is None else min(review_rounds, limits.get(key, policy.max_rounds))
        if review_rounds is not None:
            _ = self.db.project_briefs.update_one({"_id": key}, {"$set": {"products.0.editorial.review_rounds": 1}})
            intake = self.db.team_requests.find_one(team.scope) or {}
            self.assertEqual(intake["article_review_rounds"], effective_rounds)
        self.assertEqual(team.intent(original), req)
        self.assertEqual(req.mode, "editorial")
        if scheduled and overflow:
            posts += tuple(f"extra-post-{i:02}.md" for i in range(11, 11+overflow))
        stages: list[str] = []

        def reviewed_stage(number: int) -> str:
            return f"draft-polished-{number}" if polish and not (gap_at_start and number == 1) else f"draft-{number}"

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
            second = {"four.md", "two.md"} if route and stage.endswith("-2") else {"four.md"}
            stages.append(stage)
            if per_post and tools:
                self.assertEqual("--research-only" in next(iter(tools.values())).args, bool(interruption or neon))
            if interruption == "review_timeout" and stage == "fact-check-posts-2":
                raise subprocess.TimeoutExpired("reviewer", 1800)
            if interruption == "timeout" and stage == "draft-2":
                raise subprocess.TimeoutExpired("writer", 1800)
            if interruption == "initial_timeout" and stage == "draft-1" and stages.count(stage) == 1:
                raise subprocess.TimeoutExpired("writer", 1800)
            if interruption == "invalid" and stage == "draft-1" and stages.count(stage) <= 2:
                return WorkerReply(CommandOutput(0, logs/"out", logs/"err"), "completed", "invalid")
            if stage == "draft-2" and (interruption == "sleep_twice" or
                                       (interruption == "sleep" and stages.count(stage) == 1)):
                self.assertLessEqual(stages.count(stage), 2)
                stream = logs / "codex-test" / "stdout.jsonl"
                stream.parent.mkdir(parents=True, exist_ok=True)
                check = cancellation_check.get()
                assert check is not None
                event = {"type": "item.started", "item": {"type": "tool_call", "tool": "sleep"}}
                _ = stream.write_text(json.dumps({"message": event}) + "\n" + json.dumps(event)[:-1])
                check()
                with stream.open("a") as out:
                    _ = out.write("}\n")
                check()
                self.fail("a real worker sleep must interrupt the attempt")
            if interruption and not stage.startswith("draft-polished-"):
                self.assertIn("Never wait", string_field(material, "role_guide"))
            if signals and not stage.startswith("draft-polished-"):
                self.assertEqual(len(cast(list[Document], material["project_signals"])),2)
            if signals and overflow:
                self.assertEqual(material.get("post_history"),
                                 None if stage.startswith("draft-polished-") else ["2026-12-09 Last launch"])
            if scout:
                self.assertEqual("selected_topics" in material, stage == "draft-1")
                if stage == "draft-1":
                    self.assertEqual(document(material["selected_topics"])["worker"], "reader")
            if expire_checks and stage in ("draft-1", "draft-polished-1"):
                # Simulate each worker's resource check expiring mid-workflow.
                fresh.return_value = False
            elif expire_checks:
                fresh.return_value = True
            if stage.startswith("draft-polished-"):
                self.assertFalse(tools)
                self.assertEqual(agent.home, policy.agents["editor" if strict else "claude"].home)
                if strict:
                    self.assertIn("Rewrite", string_field(material, "role_guide"))
                    self.assertNotIn("Keep good prose", string_field(material, "role_guide"))
                self.assertEqual(set(document(material["project_skills"])), {"copyedit"})
                self.assertNotIn("objective", material)
                self.assertNotIn("verified_inputs", material)
                self.assertFalse(any(_cwd.iterdir()))
                if per_post:
                    items = cast(list[Document], material["posts"])
                    self.assertCountEqual([it["filename"] for it in items], posts if stage.endswith("-1") else second)
                    if route and stage.endswith("-2"):
                        self.assertEqual(material["language_feedback"], {"two.md":"Mechanical cadence."})
                    self.assertNotIn(URL, str(items))
                    self.assertIn("250" if linked else "500", string_field(material, "role_guide"))
                    for item in items:
                        body = string_field(item, "body")
                        if polish == "unchanged" and item["filename"] == "two.md":
                            item["body"] = body.upper() + "!!"
                        else:
                            item["body"] = "Edited " + body
                    if polish == "invalid":
                        items[1] = items[0]
                    output = logs / (stage + "-output")
                    _ = output.write_text(json.dumps({"posts": items[::-1]}))
                    if interruption == "polish" and stage == "draft-polished-2":
                        return WorkerReply(CommandOutput(1, output, output), "process_failed")
                    return WorkerReply(CommandOutput(0, output, output), "completed", output.read_text())
                body = string_field(material, "article")
                if route and stage != "draft-polished-1":
                    self.assertIn("Mechanical cadence", str(material["language_feedback"]))
                    self.assertTrue(body.endswith(" edited"))
                else:
                    self.assertTrue(body.endswith(stage.replace("draft-polished-", "draft-")))
                output = logs / (stage + "-output")
                suffix = URL if polish == "invalid" else " edited"
                if polish == "unchanged" or (polish == "retry_rewrite" and stages.count(stage) == 1):
                    suffix = "!!"
                _ = output.write_text(json.dumps({"markdown": body + suffix}))
                if polish == "failed":
                    return WorkerReply(CommandOutput(1, output, output), "process_failed")
                return WorkerReply(CommandOutput(0, output, output), "completed", output.read_text())
            if serial:
                self.assertEqual(material["series_episode"], episode)
            self.assertIn("Italian", string_field(material, "role_guide"))
            if stage.startswith("artwork-"):
                self.assertIn("field journal", string_field(material, "role_guide"))
            if per_post:
                self.assertIn("250" if linked else "500", string_field(material, "role_guide"))
                if linked:
                    self.assertIn("HTTPS", string_field(material, "role_guide"))
            if scoped_skills:
                want = {"operator": set(writing_skills), "researcher": {"originality"}, "architect": set(art_skills)}[string_field(material, "role")]
                self.assertEqual(set(document(material.get("project_skills", {}))), want)
                if stage.startswith("artwork-"):
                    self.assertNotIn("objective", material)
                    self.assertNotIn("project_context", material)
                    self.assertEqual(material["approved_heading"], "Two surveys")
                    self.assertEqual(material["approved_article"], "# Two surveys\n" + f"draft-{pass_at}" + (" edited" if polish else ""))
                    self.assertEqual(material["approved_charts"], [SERIES] if charts else [])
                else:
                    self.assertCountEqual(cast(list[str], document(material["project_context"])["skills"]), want)
                snapshot = active_skills.get()
                self.assertEqual({path.name for path in snapshot.directory.iterdir()} if snapshot else set(), want)
                if snapshot:
                    for skill in want:
                        self.assertEqual((snapshot.directory / skill / "references/note.txt").read_text(), skill)
            inputs = cast(list[Document], material.get("verified_inputs", []))
            if strict and stage.startswith("fact-check-"):
                before = document(material["before_rewrite"])
                self.assertTrue(before)
                self.assertNotIn("sources.md", before)
                self.assertIn("Compare", string_field(material, "role_guide"))
                if per_post:
                    self.assertEqual(set(before), set(posts) if stage.endswith("-1") else second)
                elif route:
                    self.assertEqual(before["article.md"], "# Two surveys\ndraft-1" + " edited"*(int(stage[-1])-1))
                else:
                    self.assertEqual(before["article.md"], "# Two surveys\ndraft-" + stage[-1])
                if route:
                    self.assertIn("language", string_field(material, "role_guide"))
                    if not stage.endswith("-1") and (long or stage.endswith("-2")):
                        anchors = document(material["author_originals"])
                        if long:
                            self.assertEqual(anchors["article.md"], "# Two surveys\ndraft-1")
                        else:
                            self.assertEqual(set(anchors), {"two.md"})
                            self.assertTrue(string_field(anchors,"two.md").startswith("An opinion"))
            answer: Document = {"text": stage, "verdict": "pass"}
            previous = {string_field(i, "stage"): i for i in inputs}
            if review_rounds is not None and not stage.startswith("artwork-") and not (gap_at_start and stage == "fact-check-1"):
                self.assertIn("revision_guide", material)
                current = int(stage.split("-")[-1])
                if current > 1:
                    last_check = f"fact-check-{current - 1}"
                    self.assertIn(last_check, string_field(previous[last_check], "text"))
            article_heading = "# Two surveys" + ("\nPart 2\n" if serial and stage.endswith("-2") else "")
            for tool in tools.values():
                if polish and not gap_at_start and stage == "draft-2":
                    continue  # Pure text revision, based on the prior polished draft and review.
                if per_post and stage.startswith("draft-") and stage != "draft-1":
                    self.assertIn("revision_sources", material)
                    continue
                audit = Path(tool.args[tool.args.index("--audit-file") + 1])
                if interruption == "no_evidence" and stage == "draft-1" and stages.count(stage) == 1:
                    continue
                record(audit, "browser_navigate", URL.encode())
                record(audit, "browser_snapshot", stage.encode())
            source = URL + "/story/" + "a" * 280 if linked else URL
            if per_post and stage.startswith("draft-"):
                names = cast(list[str], material["required_files_this_turn"])
                if interruption == "no_notes" and stage == "draft-1":
                    if stages.count(stage) == 1:
                        names.remove("sources.md")
                    else:
                        self.assertEqual(names, ["sources.md"])
                        self.assertEqual(len(document(material["retained_posts"])), len(posts))
                elif interruption == "missing" and stage == "draft-1":
                    if stages.count(stage) == 1:
                        names.remove("ten.md")
                        answer.update(verdict="revise", text="One story duplicates the first.", excluded_posts={"ten.md":"duplicate"})
                    else:
                        self.assertEqual(names, ["ten.md", "sources.md"])
                        self.assertEqual(len(document(material["retained_posts"])), 10)
                else:
                    self.assertEqual(names, [*posts, "sources.md"] if stage == "draft-1" else ["four.md", "sources.md"])
                def content(n: str) -> str:
                    if n == "sources.md":
                        return source
                    if not linked or (n == "four.md" and stage == "draft-1"):
                        return n + stage
                    body = "a" * 251 if n == "four.md" and stage == "draft-2" else "An opinion"
                    return body + "\n\n" + source
                answer["delivery"] = {"kind": "files", "documents": [
                    {"name": n, "source": "utf8", "content": content(n)} for n in names]}
            elif stage.startswith("fact-check-posts-"):
                if neon:
                    self.assertEqual(agent.engine, "gemini")
                    self.assertFalse(tools)
                    self.assertNotIn("browser-use", document(material["skills"]))
                    if stage == "fact-check-posts-2":
                        self.assertEqual(material["source_snapshots"], {})
                    else:
                        self.assertIn("independent snapshot", str(material["source_snapshots"]))
                draft = reviewed_stage(int(stage.split("-")[-1]))
                self.assertNotIn("writing_sample_comparison", previous[draft])
                originals = document(previous[draft]["draft_documents"])
                reviewed = set(posts) if stage == "fact-check-posts-1" else second
                self.assertEqual(set(originals), {*reviewed, "sources.md"})
                if polish:
                    self.assertIn(source, string_field(originals, "sources.md"))
                    self.assertTrue(all(string_field(originals, n).startswith("Edited ") for n in reviewed))
                    if linked and stage != "fact-check-posts-1":
                        self.assertTrue(string_field(originals, "four.md").endswith("\n\n" + source))
                self.assertCountEqual(cast(list[str], material["posts_to_review"]), reviewed)
                if stage == "fact-check-posts-1" and scheduled and overflow:
                    assigned = document(material["assigned_events"])
                    self.assertEqual(assigned, {n: f"story {i}" for i,n in enumerate(posts)})
                else:
                    self.assertNotIn("assigned_events", material)
                verdict = "pass" if linked or stage == "fact-check-posts-3" else "revise"
                def notes(n: str) -> str:
                    return source + (f"\nAttention: {URL}/{n}" if signals and n in ("one.md","four.md") else "")
                answer.update(verdict=verdict, posts=[{"filename": n, "title": n.split(".")[0], "sources": notes(n),
                              "verdict": verdict if n == "four.md" else "pass", "reason": "Check the date."}
                             for n in originals if n != "sources.md"])
                if polish == "wording":
                    for post in cast(list[Document], answer["posts"]):
                        if post["verdict"] == "revise":
                            post.update(repair="language", reason="Awkward filler.")
                if route and stage.endswith("-1"):
                    answer["verdict"] = "revise"
                    for post in cast(list[Document], answer["posts"]):
                        if post["filename"] == "two.md":
                            post.update(verdict="revise", reason="Mechanical cadence.", repair="language")
            elif gap_at_start and stage == "draft-1":
                self.assertIn("article_instructions", material)
                answer.update(verdict="revise", delivery={"kind": "files", "documents": [
                    {"name": "sources.md", "source": "utf8", "content": URL + " covers a different population."}]})
            elif gap_at_start and stage == "fact-check-1":
                self.assertIn("evidence_exhausted", string_field(material, "role_guide"))
                self.assertNotIn("originality_comparison", material)
                if serial:
                    self.assertNotIn("issue number", string_field(material, "series_instructions"))
                self.assertEqual(set(document(previous["draft-1"]["draft_documents"])), {"sources.md"})
                # An optimistic reviewer cannot send a source note to artwork as a completed article.
                answer.update(verdict="pass" if passes else "revise", evidence_exhausted=not passes,
                              text="Sample excludes this population. fact-check-1")
            elif stage.startswith("draft-"):
                if long and scoped_skills:
                    answer["writing_samples"] = ["https://example.org/actually-used"] if stage == "draft-1" else []
                self.assertEqual(agent.home, policy.agents["claude"].home)
                self.assertEqual(len(tools), 1)
                if stage == "draft-2":
                    self.assertIn("fact-check-1", previous)
                    self.assertIn(reviewed_stage(1), previous)
                    if serial:
                        finding = "No article was supplied" if gap_at_start else "Add the series label Part 2"
                        self.assertIn(finding, string_field(previous["fact-check-1"], "text"))
                answer["delivery"] = {
                    "kind": "files",
                    "documents": [
                        {
                            "name": "article.md",
                            "source": "utf8",
                            "content": article_heading + "\n" + stage,
                        },
                        {"name": "sources.md", "source": "utf8", "content": URL + (
                            "\n~~~attachment steps.txt\nCheck the totals\n~~~" if bundle and stage == "draft-2" else "")},
                    ],
                }
            elif stage.startswith("fact-check-"):
                self.assertEqual(agent.engine, "codex")
                self.assertEqual(len(tools), 1)
                draft = reviewed_stage(int(stage[-1]))
                if long and scoped_skills:
                    self.assertEqual(previous[draft]["writing_sample_comparison"], {
                        "used": ["https://example.org/actually-used"], "available": ["https://example.org/example-essay"]})
                    self.assertNotIn("openings", document(material["project_skills"]))
                self.assertEqual(
                    document(previous[draft]["draft_documents"])["article.md"],
                    article_heading + "\ndraft-1" + " edited"*int(stage[-1]) if route
                    else article_heading + "\ndraft-" + stage[-1] + (" edited" if polish else ""),
                )
                answer["verdict"] = (
                    "pass" if passes and (stage == f"fact-check-{pass_at}" or serial or bundle) else "revise"
                )
                if answer["verdict"] == "revise":
                    answer["text"] = (
                        "Source table and draft disagree. Check sample size for "
                        + stage
                    )
                if charts and answer["verdict"] == "pass":
                    answer["charts"] = [SERIES]
                if route and answer["verdict"] == "revise":
                    answer.update(repair="language", text="Mechanical cadence. " + stage)
            else:
                self.assertEqual(agent.home, policy.agents["claude-2"].home)
                self.assertFalse(tools)
                self.assertEqual(set(previous), set[str]() if scoped_skills else {reviewed_stage(pass_at), f"fact-check-{pass_at}"})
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
            patch.object(Registry, "resource_verified", return_value=True) as fresh,
            patch.object(Registry, "probe", return_value={"health": "ready"}) as refresh,
            patch("workflows.collaboration.run_turn", side_effect=turn),
        ):
            _ = team.submit(req, self.cfg.tool_servers()["p"])
            if interruption == "browser":
                self.assertEqual(self.dispatch(team),"paused")
                text = readable("/result",team.result())
                self.assertIn("审核浏览器读取中断", text)
                self.assertIn("/resume ",text)
                self.assertFalse(deliver_next(self.db,self.cfg,"p"))
                self.assertEqual(Scheduler(self.db, capacity=self.capacity).control(team.ctx,"resume"),"queued")
            if interruption == "invalid":
                self.assertEqual(self.dispatch(team),"paused")
                text = readable("/result",team.result())
                for fragment in ("短帖写作暂停","返回格式错误","未上传","/resume "):
                    self.assertIn(fragment,text)
                self.assertFalse(deliver_next(self.db,self.cfg,"p"))
                self.assertEqual(Scheduler(self.db, capacity=self.capacity).control(team.ctx,"resume"),"queued")
            if resume_research:
                notices: set[str] = set()
                for _attempt in range(2):
                    self.assertEqual(self.dispatch(team), "paused")
                    self.assertFalse(stages)
                    self.assertFalse(deliver_next(self.db, self.cfg, "p"))
                    text = readable("/result", team.result())
                    for part in ("短帖", "调研", "5/10", "1/2", "未上传", "/resume " + team.ctx.run_id):
                        self.assertIn(part, text)
                    self.assertNotIn("外部写入", text)
                    notices.add(text)
                    self.assertEqual(Scheduler(self.db, capacity=self.capacity).control(team.ctx, "resume"), "queued")
                self.assertEqual(len(notices), 2, "Repeated pauses must not get deduplicated by Telegram")
            if polish == "unchanged":
                self.assertEqual(self.dispatch(team), "polish_failed")
                self.assertEqual(stages, ["draft-1", "draft-polished-1", "draft-polished-1"])
                self.assertFalse(deliver_next(self.db, self.cfg, "p"))
                return team
            if polish in ("missing", "wrong", "failed", "invalid"):
                self.assertEqual(self.dispatch(team), "polish_failed")
                self.assertEqual(stages, ["draft-1", "draft-polished-1"] if polish in ("failed", "invalid") else ["draft-1"])
                self.assertFalse(deliver_next(self.db, self.cfg, "p"))
                self.assertEqual(team.status()["scheduler"], "done")
                self.assertIn("本轮未送审，未上传", readable("/result", team.result()))
                self.assertEqual(document(team.status()["google_drive"])["state"], "not_delivered")
                return team
            self.assertEqual(self.dispatch(team), "completed" if passes or per_post else "changes_required")
            if expire_checks:
                self.assertEqual([call.args[:2] for call in refresh.call_args_list],
                                 [("claude", "operator"), ("codex", "operator")])
            else:
                refresh.assert_not_called()
            if per_post:
                first = team.result()
                if interruption == "timeout":
                    self.assertIn("第 2 轮返修超时", readable("/result", first))
                if interruption == "sleep_twice":
                    self.assertIn("主动等待已终止", readable("/result", first))
                if interruption == "polish":
                    self.assertIn("第 2 轮润色", readable("/result", first))
                if interruption == "review_timeout":
                    self.assertIn("第 2 轮复审超时", readable("/result", first))
                    self.assertTrue(all(p["draft"] == reviewed_stage(1) for p in cast(list[Document], first["post_reviews"])))
                self.assertIn(f"{len(posts) - 1}/{len(posts)} 篇通过", readable("/result", first))
                ids = list("abcdefghijklmnopqrstuvwxyz"[:len(posts)])
                with (
                    patch.object(DriveProject, "vault", return_value=Mock(**{"for_handler.return_value": SecretStr(
                        '{"client_id":"fixture","client_secret":"test","refresh_token":"test"}')})),
                    patch.object(OAuthGrant, "access", return_value="test"),
                    patch.object(DriveProject, "day_folder", return_value="day"),
                    patch.object(DriveProject, "rejected_folder", return_value="rejected"),
                    patch.object(Drive, "allocate", return_value=[*ids, "notes"]),
                    patch.object(Drive, "upload") as upload,
                ):
                    self.assertTrue(deliver_next(self.db, self.cfg, "p"))
                    expected_uploads = [(ids[i-1], "day", f"{i:02}-{name}") for i, name in enumerate(posts, 1)]
                    expected_uploads[3] = ("d", "rejected", "审核失败-04-four.md")
                    self.assertEqual([c.args[:3] for c in upload.call_args_list],
                                     [*expected_uploads, ("notes", "day", "References.md")])
                team.retry_post("04", "request-a")
                team.retry_post("04", "request-a")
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
                                     [("d", "day", "04-four.md"), ("notes", "day", "References.md")])
                final = team.result()
                if product.workspace_copy:
                    drive = document(final["google_drive"])
                    self.assertIsNone(drive["workspace_error"])
                    saved = [team.ctx.project / n for n in cast(list[str], drive["workspace_files"])]
                    self.assertEqual(len(saved), len(posts) + 1)
                    self.assertEqual(saved[3].read_text(), (team.ws.root / "deliverables/draft-polished-3/four.md").read_text())
                    self.assertIn("04 · four · 通过", saved[-1].read_text())
                self.assertIn(f"{len(posts)}/{len(posts)} 篇通过", readable("/result", final))
                self.assertEqual([p["draft"] for p in cast(list[Document], final["post_reviews"])],
                                 [reviewed_stage(3 if name == "four.md" else 2 if route and name=="two.md" else 1)
                                  for name in posts])
                expected_stages = [stage for i in range(1, 4) for stage in
                                   dict.fromkeys([f"draft-{i}", reviewed_stage(i), f"fact-check-posts-{i}"])]
                if polish == "wording":
                    expected_stages = [s for s in expected_stages if s not in {"draft-2","draft-3"}]
                if interruption in ("timeout", "sleep_twice"):
                    expected_stages = expected_stages[:4] + expected_stages[-3:]
                if interruption == "polish":
                    expected_stages.remove("fact-check-posts-2")
                if interruption in ("sleep", "sleep_twice"):
                    expected_stages.insert(3, "draft-2")
                if interruption in ("initial_timeout", "missing", "no_evidence", "no_notes"):
                    expected_stages.insert(0, "draft-1")
                if interruption == "invalid":
                    expected_stages = ["draft-1","draft-1",*expected_stages]
                self.assertEqual(stages, expected_stages)
                return team
        last = pass_at if passes else 1 if gap_at_start else effective_rounds
        expected = [name for i in range(1, last + 1) for name in dict.fromkeys([f"draft-{i}", reviewed_stage(i), f"fact-check-{i}"])]
        if polish == "retry_rewrite":
            expected = [name for name in expected for _ in range(2 if name.startswith("draft-polished-") else 1)]
        if route:
            expected = [s for s in expected if not s.startswith("draft-") or s=="draft-1" or s.startswith("draft-polished-")]
        self.assertEqual(stages, expected + ([f"artwork-{last}"] if long and passes else []))
        return team

    def test_language_repairs_skip_writer_and_keep_approved_artwork_binding(self):
        team = self.run_edition(long=True, polish="route", pass_at=3, review_rounds=3)
        result = team.result()
        self.assertEqual(result["reviewed_draft"], "draft-polished-3")
        self.assertEqual(set(document(team.proof("draft-polished-3")["input_artifacts"])),
                         {"draft-polished-2", "fact-check-2"})
        files = final_documents(team.ws.root, result, "files")
        self.assertEqual(files["article.md"][0].read_text(), "# Two surveys\ndraft-1 edited edited edited")
        self.assertIn("article-cover.png", files)
        with self.assertRaises(RecoveryError):
            _ = final_documents(team.ws.root, {**result, "reviewed_draft": "draft-1"}, "files")

    def test_language_repairs_split_mixed_posts_and_keep_accepted_items(self):
        _ = self.run_edition(long=False, per_post=True, linked=True, scheduled=True, archive_rejected=True,
                             polish="route", scoped_skills=True)

    def test_language_repairs_resume_single_post_without_writer(self):
        _ = self.run_edition(long=False, per_post=True, scheduled=True, archive_rejected=True,
                             polish="wording", scoped_skills=True)

    def test_language_repairs_cannot_bypass_citation_defects(self):
        from workflows.x_posts import enforce_sources

        post = {"filename":"one.md", "verdict":"revise", "repair":"language", "sources":URL}
        result = enforce_sources({"posts":[post]}, {"one.md":"No source"}, 250)
        self.assertEqual(cast(list[Document],result["posts"])[0]["repair"],"author")

    def test_rewrite_uses_independent_worker_and_shows_both_versions(self):
        team = self.run_edition(long=True, polish="retry_rewrite", scoped_skills=True)
        self.assertEqual(team.proof("draft-polished-2")["worker_id"], "editor")
        result = team.result()
        self.assertEqual(result["reviewed_draft"], "draft-polished-2")
        files = final_documents(team.ws.root, result, "files")
        self.assertEqual(files["article.md"][0].read_text(), "# Two surveys\ndraft-2 edited")

    def test_rewrite_blocks_punctuation_only_article(self):
        _ = self.run_edition(long=True, polish="unchanged", scoped_skills=True)

    def test_rewrite_protects_numbers_quotes_and_ignores_formatting(self):
        from core.project_products import valid_rewrite

        old = 'I paid $20. She said "No way."'
        self.assertTrue(valid_rewrite(old, 'It cost me $20. She said "No way."'))
        for bad in ('**I paid $20!** She said "No way."', 'It cost me $25. She said "No way."',
                    'It cost me $20. She said "Fine."', 'I paid $20. She said "No way."!!'):
            self.assertFalse(valid_rewrite(old, bad))
        with self.assertRaises(ValueError):
            _ = EditorialTeam(writer="a", fact_checker="b", review_each_post=True,
                              required_polish=RequiredPolish.model_validate(
                                  {"skill": "style", "sha256": "a"*64, "rewrite_worker": "b"}))

    def test_rewrite_blocks_single_unedited_post(self):
        _ = self.run_edition(long=False, per_post=True, linked=True, polish="unchanged", scoped_skills=True)

    def test_rewrite_retry_only_includes_returned_posts(self):
        _ = self.run_edition(long=False, per_post=True, linked=True, archive_rejected=True, polish="rewrite", scoped_skills=True)

    def test_revision_timeout_delivers_previous_approvals_and_allows_targeted_retry(self):
        _ = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                             polish="required", scoped_skills=True, interruption="timeout")

    def test_worker_sleep_restarts_only_affected_revision(self):
        _ = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                             polish="required", scoped_skills=True, interruption="sleep")

    def test_interrupted_review_excludes_even_the_polished_unreviewed_revision(self):
        _ = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                             polish="required", scoped_skills=True, interruption="review_timeout")

    def test_repeated_sleep_is_bounded_and_preserves_previous_approvals(self):
        _ = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                             polish="required", scoped_skills=True, interruption="sleep_twice")

    def test_failed_revision_polish_only_publishes_previously_reviewed_files(self):
        _ = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                             polish="required", scoped_skills=True, interruption="polish")

    def test_browser_refresh_between_draft_polish_and_independent_review(self):
        _ = self.run_edition(long=True, polish="required", expire_checks=True)

    def test_required_polish_precedes_every_review_and_binds_final_copy(self):
        team = self.run_edition(long=True, polish="required", scoped_skills=True, publish_html=True)
        result = team.result()
        self.assertEqual(result["reviewed_draft"], "draft-polished-2")
        self.assertTrue(team.proof("draft-2")["text_only_revision"])
        files = final_documents(team.ws.root, result, "files")
        self.assertEqual(files["article.md"][0].read_text(), "# Two surveys\ndraft-2 edited")
        self.assertEqual(files["sources.md"][0].read_text(), URL)
        self.assertIn("draft-2 edited", files["article-publish.html"][0].read_text())
        receipt = team.ws.root / "draft-polished-2-receipt.json"
        data = load_document(receipt.read_bytes())
        self.assertEqual(data["skill"], "copyedit")
        self.assertEqual(data["output_sha256"], files["article.md"][1])
        self.assertNotEqual(data["input_sha256"], data["output_sha256"])
        receipt.unlink()
        with self.assertRaises(RecoveryError):
            _ = team.result()

    def test_required_polish_binds_scheduled_rejected_copy(self):
        team = self.run_edition(long=True, polish="required", scheduled=True, passes=False, archive_rejected=True)
        self.assertIn("draft-2 edited", team.rejected_edition()[0]["article.md"])
        _ = (team.ws.root / "deliverables/draft-polished-2/article.md").write_text("changed")
        with self.assertRaises(RecoveryError):
            _ = team.rejected_edition()

    def test_missing_polish_blocks_review(self):
        _ = self.run_edition(long=True, polish="missing", archive_rejected=True)

    def test_changed_polish_blocks_review(self):
        _ = self.run_edition(long=True, polish="wrong")

    def test_failed_polish_blocks_review(self):
        _ = self.run_edition(long=True, polish="failed")

    def test_polish_cannot_insert_a_link_before_review(self):
        _ = self.run_edition(long=True, polish="invalid")

    def test_only_source_gap_skips_polish_until_article_exists(self):
        team = self.run_edition(long=True, polish="required", scheduled=True, gap_at_start=True, serial=True)
        self.assertEqual(team.result()["reviewed_draft"], "draft-polished-2")

    def test_confirmed_gap_archives_only_final_note_without_artwork(self):
        team = self.run_edition(long=True, passes=False, gap_at_start=True, archive_rejected=True, review_rounds=6, separate_folder=True)
        originals, reason = team.rejected_edition()
        self.assertEqual(set(originals), {"sources.md"})
        self.assertIn("population", reason)
        with (
            patch.object(DriveProject, "vault", return_value=Mock(**{"for_handler.return_value": SecretStr(
                '{"client_id":"fixture","client_secret":"test","refresh_token":"test"}')})),
            patch.object(OAuthGrant, "access", return_value="test"),
            patch.object(DriveProject, "day_folder", return_value="day"),
            patch.object(DriveProject, "longform_folder", return_value="articles") as articles,
            patch.object(DriveProject, "rejected_folder", return_value="rejected") as rejected,
            patch.object(Drive, "allocate", return_value=["gap"]),
            patch.object(Drive, "upload") as upload,
        ):
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(articles.call_args.args[-1], "day")
            self.assertEqual(rejected.call_args.args[-1], "articles")
            self.assertEqual(upload.call_args.args[:3], ("gap", "rejected", "审核失败-sources.md"))
            self.assertFalse(deliver_next(self.db, self.cfg, "p"))

    def test_scheduled_gap_can_recover_with_a_narrower_article(self):
        team = self.run_edition(long=True, gap_at_start=True, scheduled=True, serial=True)
        self.assertIn("article-cover.png", final_documents(team.ws.root, team.result(), "files"))

    def test_long_article_stops_at_first_approval_within_six_rounds(self):
        team = self.run_edition(long=True, review_rounds=6, workspace_ceiling=6, pass_at=4)
        files = final_documents(team.ws.root, team.result(), "files")
        self.assertIn("draft-4", files["article.md"][0].read_text())
        self.assertIn("article-cover.png", files)

    def test_last_permitted_long_article_review_can_approve_scheduled_delivery(self):
        team = self.run_edition(long=True, scheduled=True, review_rounds=6, workspace_ceiling=6, pass_at=6)
        self.assertEqual(team.result()["reviewed_draft"], "draft-6")
        self.assertIn("article-cover.png", final_documents(team.ws.root, team.result(), "files"))

    def test_scheduled_article_archives_only_the_sixth_failed_review(self):
        team = self.run_edition(long=True, scheduled=True, review_rounds=6, workspace_ceiling=6,
                                passes=False, archive_rejected=True)
        files, reason = team.rejected_edition()
        self.assertIn("draft-6", files["article.md"])
        self.assertIn("fact-check-6", reason)
        self.assertEqual(document(team.result()["google_drive"])["state"], "pending")

    def test_article_without_workspace_override_obeys_existing_policy_ceiling(self):
        team = self.run_edition(long=True, review_rounds=6, archive_rejected=True, passes=False)
        self.assertEqual(team.record()["article_review_rounds"], team.policy.max_rounds)
        _, reason = team.rejected_edition()
        self.assertIn(f"fact-check-{team.policy.max_rounds}", reason)

    def test_whole_document_review_limits_are_independent_of_design(self):
        fields = {"writer": "claude", "fact_checker": "codex", "review_rounds": 6}
        self.assertEqual(EditorialTeam.model_validate(fields).review_rounds, 6)
        for invalid in ({**fields, "designer": "artist", "review_each_post": True},
                        {**fields, "designer": "artist", "review_rounds": 0},
                        {**fields, "designer": "artist", "review_rounds": 7}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _ = EditorialTeam.model_validate(invalid)
        with self.assertRaises(ValueError):
            _ = TeamRequest(objective="write an article", rounds=6)

    def test_polished_batch_and_single_retry_bind_exact_reviewed_files(self):
        team = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                                scoped_skills=True, polish="required")
        receipt = team.ws.root / "draft-polished-3-receipt.json"
        self.assertEqual(set(document(load_document(receipt.read_bytes())["posts"])), {"four.md"})
        _ = receipt.write_text("{}")
        with self.assertRaises(RecoveryError):
            _ = team.result()

    def test_duplicate_polished_post_blocks_review_and_upload(self):
        _ = self.run_edition(long=False, per_post=True, linked=True, polish="invalid")

    def test_missing_post_skill_blocks_review_and_upload(self):
        _ = self.run_edition(long=False, per_post=True, linked=True, polish="missing")

    def test_neon_reviews_public_linked_posts_without_receiving_tools(self):
        opened: list[str] = []

        async def pages(server: StdioTool, urls: list[str], _deadline: float, *, review_bodies: dict[str,str]) -> dict[str,str]:
            self.assertIn("--research-only", server.args)
            self.assertEqual(len(urls), 1)
            self.assertEqual(set(review_bodies), set(urls))
            opened.extend(urls)
            if len(opened) == 1:
                raise TimeoutError("transport interrupted")
            if len(opened) == 3:
                return {urls[0]: ""}
            audit = Path(server.args[server.args.index("--audit-file") + 1])
            record(audit, "browser_navigate", urls[0].encode())
            record(audit, "browser_snapshot", b"independent snapshot")
            record(audit, "research_url", urls[0].encode())
            return {urls[0]: "independent snapshot"}

        with (patch("core.agent_registry.subscription_available", return_value=True),
              patch("workflows.x_posts.read_pages", side_effect=pages) as reader):
            team = self.run_edition(long=False, scheduled=True, archive_rejected=True, per_post=True,
                                    linked=True, neon=True, polish="rewrite", scoped_skills=True)
        self.assertEqual(reader.call_count, 4)
        self.assertEqual(team.proof("fact-check-posts-2")["verdict"], "revise")
        self.assertEqual(team.proof("fact-check-posts-2")["gui_observations"], {"browser-alpha":[]})
        self.assertEqual(team.proof("fact-check-posts-3")["worker_id"], "gemini")

    def test_neon_outage_in_second_review_resumes_without_rewriting(self):
        attempts: list[str] = []

        async def snapshots(server: StdioTool, urls: list[str], _deadline: float, *, review_bodies: dict[str,str]) -> dict[str,str]:
            self.assertEqual(set(review_bodies), set(urls))
            attempts.append(urls[0])
            if len(attempts) in (2, 3):
                raise TimeoutError
            if len(attempts) == 4:
                return {urls[0]:""}
            audit = Path(server.args[server.args.index("--audit-file") + 1])
            record(audit, "browser_navigate", urls[0].encode())
            record(audit, "browser_snapshot", b"independent snapshot")
            record(audit, "research_url", urls[0].encode())
            return {urls[0]: "independent snapshot"}

        with (patch("core.agent_registry.subscription_available", return_value=True),
              patch("workflows.x_posts.read_pages", side_effect=snapshots)):
            team = self.run_edition(long=False, scheduled=True, archive_rejected=True, per_post=True,
                                    linked=True, neon=True, polish="rewrite", scoped_skills=True, interruption="browser")
        self.assertEqual(team.proof("draft-2")["attempt"],1)
        self.assertEqual(team.proof("fact-check-posts-2")["attempt"],2)

    def test_neon_unreadable_page_cannot_be_approved(self):
        from workflows.x_posts import enforce_sources

        links = [URL + "/one", URL + "/two"]
        review: Document = {"posts": [{"filename":u, "verdict":"pass", "sources":u} for u in links]}
        answer = enforce_sources(review, {u:"An opinion\n\n" + u for u in links}, 250, verified={links[0]})
        self.assertEqual([p["verdict"] for p in cast(list[Document],answer["posts"])], ["pass","revise"])

    def test_linked_manual_posts_repair_only_missing_or_oversized_item(self):
        team = self.run_edition(long=False, archive_rejected=True, per_post=True, linked=True)
        self.assertEqual(team.proof("fact-check-posts-1")["verdict"], "revise")
        self.assertIn("250", string_field(team.proof("fact-check-posts-2"), "text"))

    def test_linked_schedule_checks_source_and_preserves_url_on_retry(self):
        team = self.run_edition(long=False, scheduled=True, archive_rejected=True, per_post=True, linked=True)
        self.assertIn("HTTPS", string_field(team.proof("fact-check-posts-1"), "text"))
        self.assertEqual(team.proof("fact-check-posts-3")["verdict"], "pass")

    def test_scheduled_posts_pin_approved_versions_and_retry_only_one_rejection(self):
        team = self.run_edition(long=False, scheduled=True, archive_rejected=True, per_post=True, scoped_skills=True)
        self.assertTrue(team.proof("draft-1")["gui_observations"])
        for number in (2, 3):
            draft = team.proof(f"draft-{number}")
            self.assertEqual(draft["gui_observations"], {})
            self.assertTrue(draft["text_only_revision"])
            self.assertTrue(team.proof(f"fact-check-posts-{number}")["gui_observations"])
        _ = self.db.executions.update_one({"_id": team.ctx.run_id + "/draft-2"},
                                          {"$set": {"evidence.input_artifacts.fact-check-posts-1": "mismatch"}})
        with self.assertRaisesRegex(RecoveryError, "matching browser review"):
            _ = team.result()

    def test_frozen_signals_and_final_recount(self):
        signals = [{"url":URL+"/"+n,"signal":"1k views"} for n in ("one.md","four.md")]
        events = [{"event": f"story {i}", "signal_url":URL+"/"+str(i)} for i in range(10)]
        with patch("workflows.collaboration.read_research", return_value=events) as reader, patch(
            "core.post_signals.load_signals",return_value=signals
        ) as feed:
            team = self.run_edition(long=False,scheduled=True,per_post=True,linked=True,archive_rejected=True,
                                    polish="required",scoped_skills=True,scout=True,signals=True)
            feed.assert_called_once()
            self.assertEqual(reader.call_args.args[5]["project_signals"],signals)
            self.assertIn("2/2",readable("/result",team.result()))

    def test_preselection_precedes_only_first_draft(self):
        events = [{"event": f"story {i}"} for i in range(10)]
        with patch("workflows.collaboration.read_research", return_value=events) as reader:
            _ = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True, polish="required", scoped_skills=True, scout=True)
            reader.assert_called_once()
            self.assertEqual(reader.call_args.args[5]["minimum"], 10)

    def test_post_first_draft_timeout_retries_read_only_without_losing_workflow(self):
        _ = self.run_edition(long=False, per_post=True, linked=True, scheduled=True, archive_rejected=True,
                             polish="required", scoped_skills=True, interruption="initial_timeout")

    def test_missing_browser_evidence_never_freezes_an_unaudited_draft(self):
        _ = self.run_edition(long=False, per_post=True, linked=True, scheduled=True, archive_rejected=True,
                             polish="required", scoped_skills=True, interruption="no_evidence")

    def test_missing_sources_note_preserves_audited_bodies(self):
        events = [{"event": f"story {i}", "source":URL+f"/s{i}", "signal_url":URL+"/rank"} for i in range(11)]
        with patch("workflows.collaboration.read_research", return_value=events):
            _ = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                                 polish="required", scoped_skills=True, scout=True, overflow=1, interruption="no_notes")

    def test_unreadable_result_pauses_with_an_actionable_notice_after_one_retry(self):
        _ = self.run_edition(long=False, per_post=True, linked=True, scheduled=True, archive_rejected=True,
                             polish="required", scoped_skills=True, interruption="invalid")

    def test_missing_post_reselects_only_gap_and_preserves_overflow_through_drive(self):
        events: list[Document] = [{"event": f"story {i}", "source":URL+f"/s{i}", "signal":"listed",
                                   "signal_url":URL+"/rank"} for i in range(11)]
        original = [*events[:9], {**events[9], "event":"duplicate"}, events[10]]
        with patch("workflows.collaboration.read_research", side_effect=[original, [*events[:9],events[10],events[9]]]) as reader:
            team = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                                    polish="required", scoped_skills=True, scout=True, overflow=1, interruption="missing")
            self.assertEqual(reader.call_count,2)
            self.assertEqual(reader.call_args.args[5]["minimum"],10)
            self.assertEqual(reader.call_args.args[5]["previous_events"],[*events[:9],events[10]])
            self.assertEqual(len(cast(list[Document], team.result()["post_reviews"])),11)

    def test_scheduled_extras_reach_polish_review_drive_and_individual_retry(self):
        events = [{"event": f"story {i}"} for i in range(17)]
        with patch("workflows.collaboration.read_research", return_value=events) as reader:
            team = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                                    polish="required", scoped_skills=True, scout=True, overflow=7)
            reader.assert_called_once()
            self.assertTrue(reader.call_args.args[5]["include_all"])
            self.assertEqual(len(cast(list[Document],team.result()["post_reviews"])),17)
            self.assertEqual(document(team.record()["editorial_files"])["product_files"],
                             document(team.record()["drive_delivery"])["product_files"])

    def test_scheduled_post_history_survives_retries_and_excludes_credited_signals(self):
        history = [{"day":"2026-12-09", "event":"Last launch", "source":URL+"/old", "signal_url":URL+"/used"}]
        signals = [{"url":URL+"/"+n,"signal":"1k views"} for n in ("one.md","four.md","used")]
        events = [{"event":f"story {i}", "source":URL+f"/s{i}", "signal":"listed", "signal_url":URL+f"/{i}"}
                  for i in range(11)]
        with (
            patch("workflows.collaboration.delivered_post_history", return_value=history) as prior,
            patch("workflows.collaboration.read_research", return_value=events) as reader,
            patch("core.post_signals.load_signals", return_value=signals),
        ):
            team = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                                    polish="required", scoped_skills=True, scout=True, signals=True, overflow=1,
                                    interruption="missing")
            prior.assert_called_once()
            self.assertEqual(reader.call_count, 2)
            for call in reader.call_args_list:
                self.assertEqual(call.args[5]["post_history"], history)
            self.assertEqual(team.record()["post_history"], history)
            self.assertEqual(team.record()["post_signals"], signals[:2])

    def test_manual_post_count_does_not_expand(self):
        with patch("workflows.collaboration.read_research", return_value=[{"event":str(i)} for i in range(12)]) as reader:
            _ = self.run_edition(long=False, scheduled=False, per_post=True, linked=True, archive_rejected=True,
                                 polish="required", scoped_skills=True, scout=True, overflow=2)
            self.assertFalse(document(cast(object, reader.call_args.args[5])).get("include_all"))

    def test_shortfall_pauses_before_writing_and_resumes_same_stage(self):
        from core.research_reader import PostResearchShortfall

        events: list[Document] = [{"event": f"story {i}", "source":URL+f"/s{i}", "signal":"listed",
                   "signal_url":URL+"/"+("one.md" if not i else str(i))} for i in range(10)]
        signals = [{"url":URL+"/"+n,"signal":"1k views"} for n in ("one.md","four.md")]
        with patch("workflows.collaboration.read_research", side_effect=[
            PostResearchShortfall(events[:5], "rounds"), PostResearchShortfall(events[:5], "rounds"), events]) as reader, patch(
            "core.post_signals.load_signals",return_value=signals
        ) as feed:
            team = self.run_edition(long=False, scheduled=True, per_post=True, linked=True, archive_rejected=True,
                                    polish="required", scoped_skills=True, scout=True, signals=True, resume_research=True)
            feed.assert_called_once()
            self.assertEqual(reader.call_args.args[5]["previous_events"],events[:5])
            self.assertNotIn("research_gap",team.result())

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
            long=True, passes=False, scheduled=True, archive_rejected=True, separate_folder=True
        )
        status = team.result()
        self.assertEqual(document(status["google_drive"])["state"], "pending")
        self.assertIn("Source table and draft disagree", readable("/result", status))
        remote: dict[str, tuple[str, bytes, str]] = {}
        writes: list[str] = []

        def store(ident: str, folder: str, name: str, path: Path, sha: str) -> None:
            self.assertEqual(folder, "articles" if name == "sources.md" else "rejected-folder")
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
            patch.object(DriveProject, "longform_folder", return_value="articles") as articles,
            patch.object(DriveProject, "rejected_folder", return_value="rejected-folder") as rejected_folder,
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
            self.assertEqual([c.args[-1] for c in articles.call_args_list], ["date-folder", "date-folder"])
            self.assertEqual(rejected_folder.call_args.args[-1], "articles")
        originals = {name: content for name, content, _ in remote.values()}
        self.assertEqual(set(originals), {"审核失败-article.md", "sources.md"})
        self.assertTrue(
            originals["审核失败-article.md"].endswith(b"# Two surveys\ndraft-2")
        )
        self.assertIn(URL.encode(), originals["sources.md"])
        draft_id = next(ident for ident, value in remote.items() if value[0] == "审核失败-article.md")
        self.assertIn(("https://drive.google.com/open?id=" + draft_id).encode(), originals["sources.md"])
        self.assertEqual(len(remote), 2)
        self.assertEqual(team.result()["status"], "changes_required")
        self.assertIn("退稿已归档到 Google Drive", readable("/result", team.result()))

    def test_partially_uploaded_legacy_rejection_reuses_original_date_folder_and_names(self):
        team = self.run_edition(long=True, passes=False, scheduled=True, archive_rejected=True)
        ids = [{"name": "审核失败-article.md", "id": "remote-1"}, {"name": "审核失败-sources.md", "id": "remote-2"}]
        _ = self.db.workflow_runs.update_one(team.scope, {"$set": {"drive_delivery.ids": ids}})
        with (
            patch.object(DriveProject, "vault", return_value=Mock(**{"for_handler.return_value": SecretStr(
                '{"client_id":"fixture","client_secret":"test","refresh_token":"test"}')})),
            patch.object(OAuthGrant, "access", return_value="test"),
            patch.object(DriveProject, "day_folder", return_value="day"),
            patch.object(DriveProject, "rejected_folder") as rejected,
            patch.object(Drive, "allocate") as allocate,
            patch.object(Drive, "upload") as upload,
        ):
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
        rejected.assert_not_called()
        allocate.assert_not_called()
        self.assertCountEqual([call.args[:3] for call in upload.call_args_list],
                              [(item["id"], "day", item["name"]) for item in ids])

    def test_rejected_manual_short_blocks_if_reviewed_text_changes(self):
        team = self.run_edition(long=False, passes=False, archive_rejected=True)
        _ = (team.ws.root / "deliverables/draft-2/article.md").write_text("replaced")
        with patch("workflows.drive_delivery.transfer") as send:
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            send.assert_not_called()
        self.assertEqual(document(team.record()["drive_delivery"])["state"], "blocked")

    def test_series_writing_and_review_use_selected_story_and_record_actual_approved_title(self):
        team = self.run_edition(long=True, scheduled=True, serial=True)
        entry = document(document(team.record()["report"])["series_entry"])
        self.assertEqual((entry["number"], entry["title"], entry["ending"]), (2, "Two surveys", "draft-2"))

    def test_chart_and_cover_are_bound_to_approved_draft(self):
        with patch.dict(os.environ, AIOS_CHROMIUM=str(chrome_executable())):
            team = self.run_edition(long=True, charts=True, scheduled=True, scoped_skills=True, separate_folder=True,
                                    illustrated=True, publish_html=True)
        files = final_documents(team.ws.root, team.result(), "files")
        self.assertEqual(
            set(files),
            {"article.md", "sources.md", "article-cover.png", "article-chart-1.png", "article.pdf", "article-publish.html"},
        )
        self.assertTrue(files["article.pdf"][0].read_bytes().startswith(b"%PDF-"))
        with Image.open(files["article-cover.png"][0]) as cover:
            self.assertEqual(cover.size, (1600, 640))
        with Image.open(files["article-chart-1.png"][0]) as chart:
            self.assertEqual(chart.size, (1600, 900))
            self.assertEqual(chart.info["Source"], URL)
        with (
            patch.object(DriveProject, "vault", return_value=Mock(**{"for_handler.return_value": SecretStr(
                '{"client_id":"fixture","client_secret":"test","refresh_token":"test"}')})),
            patch.object(OAuthGrant, "access", return_value="test"),
            patch.object(DriveProject, "day_folder", return_value="day"),
            patch.object(DriveProject, "longform_folder", return_value="articles") as articles,
            patch.object(Drive, "allocate", return_value=["a", "b", "c", "d", "e", "f"]),
            patch.object(Drive, "upload") as upload,
        ):
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(articles.call_args.args[-1], "day")
        delivery = document(team.record()["drive_delivery"])
        self.assertEqual(delivery["day"], "2026-12-10")
        self.assertEqual(delivery["state"], "uploaded")
        self.assertCountEqual([c.args[1:] for c in upload.call_args_list],
                              [("articles", name, path, sha) for name, (path, sha) in files.items()])
        _ = files["article-chart-1.png"][0].write_bytes(b"replaced")
        with self.assertRaises(RecoveryError):
            _ = team.result()
        with self.assertRaises(RecoveryError):
            verify_series(
                [Series.model_validate(SERIES)],
                {"sources.md": "https://example.org/other"},
            )

    def test_scheduled_exports_use_reviewed_title_inside_product_then_date(self):
        team = self.run_edition(long=True, scheduled=True, charts=True, publish_html=True, by_title=True)
        with (
            patch.object(DriveProject, "vault", return_value=Mock(**{"for_handler.return_value": SecretStr(
                '{"client_id":"fixture","client_secret":"test","refresh_token":"test"}')})),
            patch.object(OAuthGrant, "access", return_value="test"),
            patch.object(DriveProject, "product_folder", return_value="parent") as parent,
            patch.object(DriveProject, "day_folder", return_value="day") as day,
            patch.object(Drive, "allocate", return_value=["a", "b", "c", "d", "e"]),
            patch.object(Drive, "upload") as upload,
        ):
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual(parent.call_args.args[1:], ("edition", "Features"))
            self.assertEqual(day.call_args.args[1:], ("parent", "2026-12-10"))
        files = {"Two surveys" + tail for tail in (".md", ".html", " - 来源.md", " - 封面.png", " - 图表 1.png")}
        self.assertCountEqual([call.args[1:3] for call in upload.call_args_list], [("day", n) for n in files])
        dest = team.ctx.project / "交付/Features/2026-12-10"
        self.assertEqual({p.name for p in dest.iterdir()}, files)
        page = (dest / "Two surveys.html").read_text()
        self.assertIn('download="Two surveys - 图表 1.png"', page)
        self.assertIn('download="Two surveys - 封面.png"', page)
        self.assertEqual((dest / "Two surveys.md").read_text(), "# Two surveys\ndraft-2")
        self.assertIn("article.md", final_documents(team.ws.root, team.result(), "files"))

    def test_article_bundle_repairs_missing_download_then_archives_approved_version(self):
        self.check_bundle_delivery(None)

    def test_fixed_section_replaces_title_folder_but_keeps_reviewed_attachments(self):
        self.check_bundle_delivery("Guides")

    def check_bundle_delivery(self, subfolder: str | None):
        team = self.run_edition(long=True, scheduled=True, by_title=True, bundle=True, publish_html=True, subfolder=subfolder)
        section = subfolder or "Two surveys"
        with (
            patch.object(DriveProject, "vault", return_value=Mock(**{"for_handler.return_value": SecretStr(
                '{"client_id":"fixture","client_secret":"test","refresh_token":"test"}')})),
            patch.object(OAuthGrant, "access", return_value="test"),
            patch.object(DriveProject, "product_folder", side_effect=["parent", "title"]) as parent,
            patch.object(DriveProject, "day_folder", return_value="day") as day,
            patch.object(Drive, "allocate", return_value=["a", "b", "c", "d", "e"]),
            patch.object(Drive, "upload") as upload,
        ):
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
            self.assertEqual([c.args[1:] for c in parent.call_args_list], [("edition", "Features"), ("day", section)])
            self.assertEqual(day.call_args.args[1:], ("parent", "2026-12-10"))
        dest = team.ctx.project / "交付/Features/2026-12-10" / section
        self.assertEqual((dest / "steps.txt").read_text(), "Check the totals\n")
        self.assertEqual((dest / "Two surveys.md").read_text(), "# Two surveys\ndraft-2")
        self.assertCountEqual([c.args[1:3] for c in upload.call_args_list], [("title", n.name) for n in dest.iterdir()])

    def test_title_filenames_are_bounded_basenames(self):
        names = article_filenames({"story.md": "# ../What: now? " + "界"*150, "sources.md": "# Private"})
        for name in names.values():
            self.assertNotIn("/", name)
            self.assertFalse(name.startswith("."))
            self.assertLessEqual(len(name.encode()), 230)
        self.assertIn("What： now？", names["story.md"])

    def test_archived_article_uses_final_title_and_separate_rejection_folder(self):
        team = self.run_edition(long=True, passes=False, scheduled=True, archive_rejected=True, by_title=True)
        with (
            patch.object(DriveProject, "vault", return_value=Mock(**{"for_handler.return_value": SecretStr(
                '{"client_id":"fixture","client_secret":"test","refresh_token":"test"}')})),
            patch.object(OAuthGrant, "access", return_value="test"),
            patch.object(DriveProject, "product_folder", return_value="parent"),
            patch.object(DriveProject, "day_folder", return_value="day"),
            patch.object(DriveProject, "rejected_folder", return_value="rejected"),
            patch.object(Drive, "allocate", return_value=["a", "b"]),
            patch.object(Drive, "upload") as upload,
        ):
            self.assertTrue(deliver_next(self.db, self.cfg, "p"))
        self.assertCountEqual([call.args[1:3] for call in upload.call_args_list],
                              [("day", "Two surveys - 来源.md"), ("rejected", "审核失败-Two surveys.md")])
        dest = team.ctx.project / "交付/Features/2026-12-10"
        self.assertIn("审核失败-Two surveys.md", (dest / "Two surveys - 来源.md").read_text())
        self.assertIn("退稿原因", (dest / "退稿/审核失败-Two surveys.md").read_text())

    def test_long_article_with_no_comparable_data_gets_only_a_cover(self):
        team = self.run_edition(long=True, scoped_skills=True)
        self.assertEqual(
            set(final_documents(team.ws.root, team.result(), "files")),
            {"article.md", "sources.md", "article-cover.png"},
        )

    def test_manual_illustrated_article_without_chart_keeps_approved_text(self):
        with patch.dict(os.environ, AIOS_CHROMIUM=str(chrome_executable())):
            team = self.run_edition(long=True, illustrated=True)
        files = final_documents(team.ws.root, team.result(), "files")
        self.assertEqual(set(files), {"article.md", "sources.md", "article-cover.png", "article.pdf"})
        self.assertEqual(files["article.md"][0].read_text(), "# Two surveys\ndraft-2")
        _ = files["article.pdf"][0].write_bytes(b"replaced")
        with self.assertRaises(RecoveryError):
            _ = team.result()

    def test_manual_publish_html_without_pdf_binds_only_the_approved_draft(self):
        team = self.run_edition(long=True, publish_html=True)
        files = final_documents(team.ws.root, team.result(), "files")
        self.assertEqual(set(files), {"article.md", "sources.md", "article-cover.png", "article-publish.html"})
        page = files["article-publish.html"][0]
        self.assertIn("draft-2", page.read_text())
        self.assertNotIn("draft-1", page.read_text())
        self.assertNotIn(URL, page.read_text())
        _ = page.write_text("replaced")
        with self.assertRaises(RecoveryError):
            _ = team.result()
