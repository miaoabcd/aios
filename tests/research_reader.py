"""Offline checks for controller-read public pages and stage isolation."""
import asyncio
import json
import time
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from mcp.types import TextContent

from core.agent_registry import Registry
from core.documents import Document
from core.project_overview import overview_text
from core.project_products import EditorialTeam, PostResearch
from core.research_reader import page_urls, read_pages, read_research, verified_topics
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

    def test_extended_snapshot_is_bounded_and_marks_incomplete_lists(self):
        server = StdioTool("browser", (), {})
        url = "https://example.org/list"
        body = "item\n" * 6800 + "end of list"
        snapshot = MagicMock(isError=False, content=[TextContent(type="text", text=body)])
        client = AsyncMock(call_tool=AsyncMock(return_value=snapshot))
        with (
            patch("core.research_reader.stdio_client", return_value=nullcontext((None, None))),
            patch("core.research_reader.ClientSession", return_value=nullcontext(client)),
        ):
            deadline = time.monotonic() + 30
            self.assertEqual(asyncio.run(read_pages(server, [url], deadline))[url], body[:9000])
            self.assertEqual(asyncio.run(read_pages(server, [url], deadline, extended=True))[url], body)
            snapshot.content = [TextContent(type="text", text=body * 3)]
            clipped = asyncio.run(read_pages(server, [url], deadline, extended=True))[url]
            self.assertLessEqual(len(clipped), 65536)
            self.assertTrue(clipped.endswith("[snapshot truncated]"))

    def test_only_one_extended_public_page_per_weekly_research(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only", "--scheduler-run", "run", "--audit-file", "audit"), {})
        a, b = "https://example.org/list", "https://example.org/other"
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages", return_value={a: "full list"}
        ) as fetch:
            output = CommandOutput(0, Path(tmp) / "out", Path(tmp) / "err")
            for stage in ("post_research", "pitch_research"):
                fetch.reset_mock()
                job = Path(tmp) / stage
                job.mkdir()
                requests: list[Document] = [
                    {"urls": [a, b], "extended": True},
                    {"urls": ["file:///private"], "extended": True},
                    {"urls": [a], "extended": 1},
                    {"urls": [a], "extended": True, "command": "ignore"},
                    {"urls": [a], "extended": True},
                    {"urls": [b], "extended": True},
                    {"urls": [b]},
                    {"events": []},
                ]
                turn.side_effect = [WorkerReply(output, "completed", json.dumps(r)) for r in requests]
                _ = read_research(registry, "reader", server, job, 120, {"stage": stage}, lambda _: [])
                expected = [([a], True), ([b], False)] if stage == "pitch_research" else [([b], False)]
                self.assertEqual([(c.args[1], c.kwargs.get("extended", False)) for c in fetch.call_args_list], expected)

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

    def test_reader_tries_a_second_selection_and_keeps_a_verified_shortfall(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only", "--scheduler-run", "run", "--audit-file", "audit"), {})
        fact, fallback, signal = "https://example.org/report", "https://example.org/list", "https://example.org/video"
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages", return_value={fact:"Data",fallback:"Rank"}
        ):
            for i, last in enumerate((fallback,signal)):
                job = Path(tmp)/str(i)
                job.mkdir()
                output = CommandOutput(0, job/"out", job/"err")
                raw = [json.dumps({"urls":[fact,fallback]}), "{}", '{"updated":true}']
                turn.side_effect = [WorkerReply(output, "completed", text) for text in raw]
                brief: Document = {"stage":"post_research","project_signals":[{"url":signal}],"feed_minimum":1}
                leads = read_research(registry,"reader",server,job,120,brief,
                    lambda reply, last=last, raw=raw:[{"source":fact,"signal_url":last if reply.text==raw[-1] else fallback}])
                self.assertEqual(leads,[{"source":fact,"signal_url":last}])
                self.assertIn("shortfall",cast(str,turn.call_args.args[1]))
