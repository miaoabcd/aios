"""Offline checks for controller-read public pages and stage isolation."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase
from unittest.mock import MagicMock, patch

from core.agent_registry import Registry
from core.documents import Document
from core.project_overview import overview_text
from core.project_products import EditorialTeam, PostResearch
from core.research_reader import page_urls, read_research, verified_topics
from core.tool_receipts import record
from workers._process import CommandOutput
from workers.mcp import StdioTool
from workers.reply import WorkerReply


class ReaderTests(TestCase):
    def test_independence(self):
        research = PostResearch(worker="reader", skills=("topic", "scope"))
        for worker in ("writer", "check"):
            with self.assertRaises(ValueError):
                _ = EditorialTeam(writer="writer", fact_checker="check", review_each_post=True,
                                  post_research=research.model_copy(update={"worker": worker}))
        with self.assertRaises(ValueError):
            _ = EditorialTeam(writer="writer", fact_checker="check", post_research=research)
        self.assertNotIn("post_research", EditorialTeam(writer="old", fact_checker="other").model_dump())

    def test_readable_team_assignment(self):
        view: Document = {"project": "p", "workers": [], "purpose": "News", "schedules": [],
                          "worker_pool": "custom", "more_schedules": False, "planning_models": {}, "data_classes": [],
                          "drive": {"connected": False}, "limits": {}, "skills": [], "products": [],
                          "editorial_teams": {"notes": {"writer": "author", "fact_checker": "checker",
                                                          "post_research": {"worker": "scout"}}}}
        self.assertIn("scout", overview_text(view))
        view.update(product_parents={"notes": "Features"}, product_folders={"notes": "Guides"},
                    drive={"connected": True, "date_timezone": "UTC"},
                    editorial_teams={"notes": {"writer": "writer", "fact_checker": "reviewer", "article_bundle": True}})
        text = overview_text(view)
        self.assertIn("Features/YYYY-MM-DD/Guides/", text)
        self.assertNotIn("按标题建目录", text)
        view["drive"] = {"connected": True}
        self.assertIn("Features/Guides/", overview_text(view))

    def test_navigation_data_only(self):
        self.assertEqual(page_urls({"urls": ["https://example.org", "https://example.org"]}), ["https://example.org"])
        for value in ("file:///tmp/x", "http://bad", "https://a:b@example.org", "https://", "https://a b"):
            with self.assertRaises(ValueError):
                _ = page_urls({"urls": [value]})
        with self.assertRaises(ValueError):
            _ = page_urls({"urls": ["https://example.org"], "command": "ignore"})

    def test_visited_pairs_only(self):
        with TemporaryDirectory() as tmp:
            audit = Path(tmp) / "audit"
            lead = {"event": "Release", "source": "https://example.org/news",
                    "signal": "Most discussed", "signal_url": "https://example.com/list"}
            data = json.dumps({"events": [lead, lead]})
            record(audit, "browser_snapshot", b"snapshot")
            record(audit, "research_url", lead["source"].encode())
            with self.assertRaises(ValueError):
                _ = verified_topics(data, audit, "browser:p", 1)
            record(audit, "research_url", lead["signal_url"].encode())
            self.assertEqual(verified_topics(data, audit, "browser:p", 1), [lead])
            with self.assertRaises(ValueError):
                _ = verified_topics(data, audit, "browser:p", 2)

    def test_text_only_reader_uses_isolated_calls(self):
        allocate = MagicMock()
        agents = {"reader": MagicMock(engine="gemini")}
        options = MagicMock(model="gemini-4-neon", effort="high")
        roster = MagicMock(effective=MagicMock(return_value=options))
        registry = cast(Registry, MagicMock(policy=MagicMock(agents=agents), roster=roster, allocate=allocate))
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages", return_value={"https://example.org": "Page text"}
        ) as fetch:
            job = Path(tmp)
            output = CommandOutput(0, job / "out", job / "err")
            turn.side_effect = [WorkerReply(output, "completed", raw) for raw in
                                ('{"urls":["https://example.org"]}', '{"events":[]}')]
            server = StdioTool("browser", ("--research-only", "--scheduler-run", "run", "--audit-file", "audit"), {})
            answer = read_research(registry, "reader", server, job, 120, {"topic": "public"},
                                   lambda reply: [] if reply.text == '{"events":[]}' else self.fail("invalid result"))
            self.assertEqual(answer, [])
            self.assertEqual(allocate.call_count, 2)
            fetch.assert_called_once()
            self.assertIn("Page text", cast(str, turn.call_args.args[1]))
            self.assertEqual(turn.call_args.kwargs["effort"], "high")
            self.assertNotIn("tools", turn.call_args.kwargs)
            job = job / "partial"
            job.mkdir()
            turn.side_effect = [WorkerReply(output, "completed", raw) for raw in
                                ('{"urls":["https://example.org","https://example.com"]}', '{"events":[]}')]
            fetch.return_value = {"https://example.org": "One", "https://example.com": "Two"}
            good: Document = {"source": "https://example.org", "signal_url": "https://example.com"}
            result = read_research(registry, "reader", server, job, 120, {"stage": "pitch_research"},
                                   lambda _: [good, {**good, "source": "https://example.net"}])
            self.assertEqual(result, [good])
